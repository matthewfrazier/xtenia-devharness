#!/usr/bin/env python3
"""Push files to the X4 via the harness `write` USB-CDC command.

Protocol (matches XteniaDevHarness):
    host:   write <remote_path> <size>\n
    device: L: write_ready path=<...> size=<...>\n
    host:   <size> raw bytes>
    device: L: write_done\n   (or  E: write-failed\n)
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import serial


def upload_one(s: serial.Serial, local: Path, remote: str) -> bool:
    if not local.exists():
        print(f"  ✗ missing local file: {local}", file=sys.stderr)
        return False
    data = local.read_bytes()
    n = len(data)
    print(f"  → {remote}  ({n} B) ", end="", flush=True)

    # Robust pre-flight cleanup: read-and-discard for 200 ms so the device
    # has a chance to flush any residual bytes from a prior failed upload
    # (which otherwise poison the lib's command parser as garbage chars).
    s.reset_input_buffer()
    end = time.time() + 0.2
    while time.time() < end:
        if s.read(4096):
            continue
        time.sleep(0.01)

    s.write(f"write {remote} {n}\n".encode())
    s.flush()

    # wait for write_ready
    end = time.time() + 5
    line = b""
    ready = False
    while time.time() < end:
        c = s.read(256)
        if not c:
            continue
        line += c
        if b"\nL: write_ready" in b"\n" + line or line.startswith(b"L: write_ready"):
            ready = True
            break
        if b"E: " in line or b"!" in line:
            print(f"\n    DEVICE REJECT: {line.decode('utf-8', 'replace').strip()}",
                  file=sys.stderr)
            return False
    if not ready:
        print(f"\n    no write_ready; got: {line!r}", file=sys.stderr)
        return False

    # Stream payload in small chunks with deliberate pacing.
    # Device-side HWCDC RX buffer is 256 B by default and the SD f.write()
    # blocks long enough that the buffer overflows if we fire off larger
    # chunks at line rate. 128-byte chunks with a 4 ms inter-chunk sleep
    # keeps the device's readBytes path fed reliably.
    #
    # Bail out early if we see write-failed mid-stream to avoid spilling
    # the rest of the payload into the lib's command parser.
    CHUNK = 128
    sent = 0
    aborted = False
    # Accumulate any device output that arrives during the send. Small files
    # may complete (write_done) before we finish streaming, so we MUST keep
    # the bytes — otherwise the post-loop wait below misses the ack.
    pre_done = b""
    while sent < n:
        chunk = data[sent:sent + CHUNK]
        s.write(chunk)
        s.flush()
        sent += len(chunk)
        time.sleep(0.004)
        if s.in_waiting:
            pre_done += s.read(s.in_waiting)
            if b"write-failed" in pre_done or b"E: write-" in pre_done:
                print(f"\n    aborted mid-stream at {sent}/{n}: "
                      f"{pre_done.decode('utf-8', 'replace').strip()}",
                      file=sys.stderr)
                aborted = True
                break
    if aborted:
        return False

    # wait for write_done or write-failed. Seed the buffer with anything
    # we already accumulated during the streaming phase (small files may
    # complete before we finish writing).
    end = time.time() + 30
    out = pre_done
    if b"L: write_done" in out:
        print("ok")
        return True
    while time.time() < end:
        c = s.read(256)
        if not c:
            continue
        out += c
        if b"L: write_done" in out:
            print("ok")
            return True
        if b"E: write-failed" in out:
            print(f"FAIL: {out.decode('utf-8', 'replace').strip()}", file=sys.stderr)
            return False
    print(f"timeout; tail: {out.decode('utf-8', 'replace').strip()}", file=sys.stderr)
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="/dev/xteink")
    ap.add_argument("--baud", type=int, default=921600)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--pair", nargs=2, metavar=("LOCAL", "REMOTE"),
                   help="upload one file")
    g.add_argument("--pairs", nargs="+",
                   help="alternating LOCAL REMOTE pairs (even count)")
    args = ap.parse_args()

    if args.pairs and len(args.pairs) % 2 != 0:
        ap.error("--pairs needs an even number of arguments")

    s = serial.Serial(args.port, args.baud, timeout=0.3)
    time.sleep(0.3)
    s.reset_input_buffer()

    # ping check
    s.write(b"ping\n"); s.flush()
    time.sleep(0.4)
    out = s.read(2048)
    if b"PONG" not in out:
        print(f"device not responding: {out!r}", file=sys.stderr)
        sys.exit(2)

    pairs = []
    if args.pair:
        pairs = [(args.pair[0], args.pair[1])]
    else:
        for i in range(0, len(args.pairs), 2):
            pairs.append((args.pairs[i], args.pairs[i + 1]))

    ok_count = 0
    for local, remote in pairs:
        if upload_one(s, Path(local), remote):
            ok_count += 1

    print(f"\n{ok_count}/{len(pairs)} uploaded")
    sys.exit(0 if ok_count == len(pairs) else 1)


if __name__ == "__main__":
    main()
