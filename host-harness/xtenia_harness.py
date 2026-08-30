#!/usr/bin/env python3
"""Xtenia X4 dev-harness host driver.

Talks the protocol described in tools/PROTOCOL.md to a device flashed with
the XteniaDevHarness library. Runs scenarios, captures frames as PNG +
optional MP4, decodes PC-sample profiler output into a flame graph.

Usage:
    xtenia_harness.py --port /dev/ttyACM0 --elf path/to/firmware.elf
    xtenia_harness.py --port /dev/ttyACM0 scenario scenarios/page_turn.yaml
    xtenia_harness.py --port /dev/ttyACM0 dump-fb --out frames/now.png
    xtenia_harness.py --port /dev/ttyACM0 profile --duration 10 --out prof.svg

Designed to run unattended in CI; resilient to disconnect/reconnect (auto
re-syncs on the next READY line).
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from pathlib import Path
from typing import Callable, Iterator, Optional

try:
    import serial
except ImportError:
    print("Need pyserial. pipx inject platformio pyserial (or pip install pyserial).",
          file=sys.stderr)
    sys.exit(2)


# Workspace root used to anchor default output paths regardless of cwd.
WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
VIDEO_ROOT = WORKSPACE_ROOT / ".videos"
FRAME_ROOT = WORKSPACE_ROOT / "measurements" / "frames"
PROFILE_ROOT = WORKSPACE_ROOT / "measurements" / "profiles"
LOG_ROOT = WORKSPACE_ROOT / "measurements" / "logs"


def _ts_slug() -> str:
    """ISO-8601 timestamp safe for filenames (no colons)."""
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%dT%H-%M-%S")


# ---------------------------------------------------------------- protocol --

LINE_TAGS = ("R:", "B:", "T:", "P:", "H:", "M:", "L:", "E:", "F:", "!", "#")


@dataclasses.dataclass
class FrameMeta:
    w: int
    h: int
    bpp: int
    nbytes: int
    mode: int
    ts_ms: int
    crc32: int


@dataclasses.dataclass
class RefreshEvent:
    mode: int
    refresh_ms: int
    busy_ms: int
    crc32_hex: str
    received_ms: float


@dataclasses.dataclass
class CycleMark:
    label: str
    entering: bool
    cycles: int
    received_ms: float


# --------------------------------------------------------------- transport --

class Device:
    """Async-friendly wrapper over a pyserial port. Reads in a worker thread,
    queues parsed events into per-type deques. Binary blocks are read inline
    in the worker thread to preserve framing."""

    def __init__(self, port: str, baud: int = 921600, log_dir: Optional[Path] = None):
        self.port = port
        self.baud = baud
        self.ser = serial.Serial(port, baud, timeout=0.05)
        self.refreshes: deque[RefreshEvent] = deque(maxlen=2048)
        self.frames: deque[tuple[FrameMeta, bytes]] = deque(maxlen=64)
        # ls/get/put results. `files` receives (path, bytes) per `R_FILE:` block.
        self.files: deque[tuple[str, bytes]] = deque(maxlen=16)
        self.marks: deque[CycleMark] = deque(maxlen=8192)
        self.samples: list[int] = []  # raw PC values
        self.heap: deque[dict] = deque(maxlen=1024)
        self.logs: deque[str] = deque(maxlen=4096)
        self.errors: deque[str] = deque(maxlen=512)
        self.ready = threading.Event()
        self.stop = threading.Event()
        self._buf = bytearray()
        self.log_dir = log_dir
        if log_dir:
            log_dir.mkdir(parents=True, exist_ok=True)
            self._raw_log = open(log_dir / f"raw-{int(time.time())}.log", "wb")
        else:
            self._raw_log = None
        self._thr = threading.Thread(target=self._reader, daemon=True)
        self._thr.start()

    def close(self):
        # Stop the reader and let it exit BEFORE closing the port. Closing
        # first leaves the thread blocked in pyserial's read() with the fd
        # pulled out from under it, which raises rather than returning empty
        # and printed a TypeError traceback on every clean shutdown. The read
        # timeout is 50 ms, so this join is short.
        self.stop.set()
        thr = getattr(self, "_thr", None)
        if thr is not None and thr.is_alive():
            thr.join(timeout=1.0)
        try: self.ser.close()
        except: pass
        if self._raw_log:
            try: self._raw_log.close()
            except: pass

    # -- send -----------------------------------------------------------------
    def send(self, line: str):
        if not line.endswith("\n"):
            line += "\n"
        self.ser.write(line.encode())
        self.ser.flush()
        if self._raw_log:
            self._raw_log.write(b"<< " + line.encode())

    def send_bytes(self, data: bytes):
        """Push a binary payload after a `write <path> <size>` command has
        been acknowledged with `write_ready`. Rate-limited below sustained
        LittleFS write throughput (~80 KB/s worst case for 4 KB sector
        erases) — unpaced bursts overflow the CDC RX ring during a flash
        erase and the lost bytes are unrecoverable without a chunk-ack
        protocol."""
        chunk = 4096
        pause = 0.070  # ~58 KB/s sustained — safely under the erase-bound ceiling
        for i in range(0, len(data), chunk):
            self.ser.write(data[i:i + chunk])
            self.ser.flush()
            time.sleep(pause)
        if self._raw_log:
            self._raw_log.write(f"<< [binary {len(data)} bytes]\n".encode())

    # -- reader thread --------------------------------------------------------
    def _read_chunk(self, n: int) -> Optional[bytes]:
        """Read from the port, tolerating it disappearing underneath us.

        A reset (or a close from another path) can invalidate the fd while
        this thread is inside read(). Treat that as end-of-stream rather than
        letting the exception escape and kill the thread noisily.
        """
        try:
            return self.ser.read(n)
        except Exception:
            self.stop.set()
            return None

    def _readline(self) -> Optional[bytes]:
        # Read up to a newline using accumulated buffer.
        while b"\n" not in self._buf:
            if self.stop.is_set():
                return None
            chunk = self._read_chunk(1024)
            if not chunk:
                return None
            self._buf.extend(chunk)
        nl = self._buf.index(b"\n")
        line = bytes(self._buf[:nl])
        del self._buf[:nl + 1]
        return line

    def _readbytes(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n and not self.stop.is_set():
            need = n - len(out)
            if self._buf:
                take = min(len(self._buf), need)
                out.extend(self._buf[:take])
                del self._buf[:take]
                continue
            chunk = self._read_chunk(min(need, 4096))
            if chunk is None:
                break
            if chunk:
                out.extend(chunk)
        return bytes(out)

    def _reader(self):
        while not self.stop.is_set():
            line = self._readline()
            if line is None:
                time.sleep(0.01)
                continue
            if self._raw_log:
                self._raw_log.write(b">> " + line + b"\n")
            try:
                self._dispatch(line.decode("utf-8", errors="replace").rstrip("\r"))
            except Exception as e:
                self.errors.append(f"dispatch-failed: {e!r} on {line!r}")

    def _dispatch(self, line: str):
        if line == "READY":
            self.ready.set()
            return
        if not line:
            return
        if line.startswith("# ") or line.startswith("#"):
            self.logs.append(line)
            return
        if line.startswith("L:"):
            self.logs.append(line[3:].strip()); return
        if line.startswith("E:"):
            self.errors.append(line[3:].strip()); return
        if line.startswith("!"):
            self.errors.append(line[1:].strip()); return
        if line.startswith("R:"):
            self._on_refresh(line); return
        if line.startswith("B:"):
            self.logs.append(line); return
        if line.startswith("T:"):
            self._on_mark(line); return
        if line.startswith("M:"):
            self.logs.append(line); return
        if line.startswith("H:"):
            self._on_heap(line); return
        if line.startswith("F:"):
            self._on_frame(line); return
        if line.startswith("R_FILE:"):
            self._on_file(line); return
        if line.startswith("P:"):
            self._on_profile(line); return
        if line.startswith("PONG"):
            self.logs.append(line); return
        # Boot diagnostics or stray; record.
        self.logs.append(line)

    def _on_refresh(self, line: str):
        # `R: <mode> <ms> <busy_ms> <hash16>`
        try:
            _, mode, refresh_ms, busy_ms, h = line.split()
            self.refreshes.append(RefreshEvent(int(mode), int(refresh_ms),
                                               int(busy_ms), h, time.time() * 1000))
        except ValueError:
            self.errors.append(f"bad refresh line: {line!r}")

    def _on_mark(self, line: str):
        # `T: <label> <enter|exit> <cycles>`
        try:
            _, label, dir_, cyc = line.split(maxsplit=3)
            self.marks.append(CycleMark(label, dir_ == "enter", int(cyc),
                                        time.time() * 1000))
        except ValueError:
            self.errors.append(f"bad mark line: {line!r}")

    def _on_heap(self, line: str):
        # `H: free=<bytes> largest=<bytes> task=<name> stack_hw=<bytes>`
        kv = dict(re.findall(r"(\w+)=(\S+)", line))
        for k in ("free", "largest", "stack_hw"):
            if k in kv:
                try: kv[k] = int(kv[k])
                except: pass
        kv["received_ms"] = time.time() * 1000
        self.heap.append(kv)

    def _on_frame(self, header: str):
        # `F: w=<W> h=<H> bpp=<B> bytes=<N> mode=<m> ts=<ms> hash=<crc>`
        kv = dict(re.findall(r"(\w+)=(\S+)", header))
        try:
            meta = FrameMeta(
                w=int(kv["w"]), h=int(kv["h"]), bpp=int(kv["bpp"]),
                nbytes=int(kv["bytes"]), mode=int(kv["mode"]),
                ts_ms=int(kv["ts"]), crc32=int(kv["hash"], 16),
            )
        except (KeyError, ValueError) as e:
            self.errors.append(f"bad frame header: {header!r}: {e}")
            return
        data = self._readbytes(meta.nbytes)
        end_line = self._readline()  # consume terminator
        # ... `END`
        self.frames.append((meta, data))

    def _on_file(self, header: str):
        # `R_FILE: path=<p> size=<n>` then <n> bytes then a bare `\n`.
        kv = dict(re.findall(r"(\w+)=(\S+)", header))
        try:
            path = kv["path"]
            n = int(kv["size"])
        except (KeyError, ValueError) as e:
            self.errors.append(f"bad R_FILE header: {header!r}: {e}")
            return
        data = self._readbytes(n)
        self._readline()  # consume trailing newline
        self.files.append((path, data))

    def _on_profile(self, header: str):
        # `P: samples=<N> rate_hz=<R> ts=<ms>`
        kv = dict(re.findall(r"(\w+)=(\S+)", header))
        n = int(kv.get("samples", "0"))
        if n == 0:
            self._readline()  # consume END
            return
        raw = self._readbytes(n * 4)
        self._readline()  # consume END
        for i in range(0, len(raw), 4):
            self.samples.append(struct.unpack_from("<I", raw, i)[0])


# ---------------------------------------------------------------- decoders --

def pbm_from_fb(meta: FrameMeta, data: bytes) -> bytes:
    """Wrap a 1-bpp framebuffer in a P4 PBM. SSD1677 stores 1=white, 0=black;
    PBM uses 1=black, 0=white — so we invert."""
    inv = bytes(b ^ 0xFF for b in data)
    header = f"P4\n{meta.w} {meta.h}\n".encode()
    return header + inv


# Default rotation for the X4: SSD1677 framebuffer is native landscape
# (800x480), but snapix/papyrix/upstream typically render portrait UI. Rotating
# the captured fb 90° CW produces an image matching what's visible on screen.
# Override per-scenario via the `rotate` capture-frame arg.
DEFAULT_ROTATE_DEG = int(os.environ.get("XTENIA_FRAME_ROTATE", "90"))


def write_frame(meta: FrameMeta, data: bytes, out: Path,
                rotate_deg: Optional[int] = None):
    """Save a captured framebuffer. `rotate_deg` ∈ {0, 90, 180, 270} rotates
    counter-clockwise before save (so 90 CW = 270 CCW). Defaults to
    `DEFAULT_ROTATE_DEG` to match physical on-screen orientation."""
    pbm = pbm_from_fb(meta, data)
    rot = rotate_deg if rotate_deg is not None else DEFAULT_ROTATE_DEG
    rot %= 360

    if rot == 0 and out.suffix.lower() == ".pbm":
        out.write_bytes(pbm)
        return

    # Use Pillow for any non-trivial path (rotation or non-PBM target).
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(pbm))
        if rot:
            # PIL rotate is counter-clockwise; user wants the captured fb
            # rotated 90° CW (default) so the image matches what's on screen.
            img = img.rotate(-rot, expand=True)
        img.save(out)
        return
    except ImportError:
        pass

    if rot == 0 and shutil.which("convert"):
        subprocess.run(["convert", "pbm:-", str(out)], input=pbm, check=True)
        return
    if shutil.which("convert"):
        subprocess.run(["convert", "pbm:-", "-rotate", str(rot),
                        str(out)], input=pbm, check=True)
        return
    raise RuntimeError("Need Pillow or ImageMagick `convert` to rotate or "
                       "write non-PBM frames")


_TS_RX = re.compile(r"-ts(\d+)\.(?:png|pbm|jpg|jpeg)$", re.I)


def _frame_ts_ms(p: Path) -> Optional[int]:
    m = _TS_RX.search(p.name)
    return int(m.group(1)) if m else None


def make_video(frame_dir: Path, out: Path, fps: float = 1.0,
               realtime: bool = False, last_hold_s: float = 1.0):
    """Stitch captured frames into an MP4.

    Two modes:
      * fixed fps (default 1.0) — each frame holds for 1/fps seconds. Good for a
        quick scan; the video clock is decoupled from the device clock.
      * realtime (--realtime) — frame N holds for (ts_{N+1} - ts_N) seconds, so
        the video plays at literal device wallclock. Reveals end-to-end
        performance (refresh + thinking + IO between turns), not just refresh
        time. Requires frames to be saved with `-ts<millis>` in the filename
        (the default scenario template does this); falls back to fixed fps if
        any frame lacks a timestamp.
    """
    if not shutil.which("ffmpeg"):
        raise RuntimeError("Need ffmpeg in PATH")
    frames = sorted(p for p in frame_dir.glob("*.png")) or \
             sorted(p for p in frame_dir.glob("*.pbm"))
    if not frames:
        raise RuntimeError(f"No frame images in {frame_dir}")

    durations: list[float] = []
    if realtime:
        ts = [_frame_ts_ms(f) for f in frames]
        if any(t is None for t in ts):
            print("WARN: some frames lack -ts<ms> in filename; "
                  "falling back to fixed fps", file=sys.stderr)
            realtime = False
    if realtime:
        for i in range(len(frames) - 1):
            d = max(0.05, (ts[i + 1] - ts[i]) / 1000.0)  # type: ignore
            durations.append(d)
        durations.append(last_hold_s)
    else:
        durations = [1.0 / fps] * len(frames)

    list_path = frame_dir / "_concat.txt"
    lines = []
    for f, d in zip(frames, durations):
        lines.append(f"file '{f.name}'")
        lines.append(f"duration {d:.4f}")
    # ffmpeg concat needs the last file repeated to honor its duration
    lines.append(f"file '{frames[-1].name}'")
    list_path.write_text("\n".join(lines) + "\n")
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_path),
         "-vsync", "vfr", "-pix_fmt", "yuv420p", str(out)],
        cwd=frame_dir, check=True,
    )


def symbolicate(elf: Path, samples: list[int]) -> list[tuple[int, str]]:
    """Run riscv32-esp-elf-addr2line once over the deduplicated PC set; return
    (count, qualified_symbol) tuples sorted by count desc."""
    if not samples:
        return []
    counts = Counter(samples)
    pcs = list(counts.keys())
    a2l = shutil.which("riscv32-esp-elf-addr2line") or _find_pio_a2l()
    if not a2l:
        raise RuntimeError("riscv32-esp-elf-addr2line not in PATH; run via `pio run` once to install")
    args = [a2l, "-e", str(elf), "-f", "-C", "-i", "-p"]
    proc = subprocess.run(args + [f"0x{p:x}" for p in pcs],
                          capture_output=True, text=True, check=True)
    lines = [l.strip() for l in proc.stdout.splitlines() if l.strip()]
    # addr2line emits one line per query (with -i it can emit multiple lines per query;
    # we use -p to get a single packed line per PC).
    out = []
    for pc, sym in zip(pcs, lines):
        out.append((counts[pc], sym))
    out.sort(reverse=True)
    return out


def _find_pio_a2l() -> Optional[str]:
    for root in [Path.home() / ".platformio/packages/toolchain-riscv32-esp/bin"]:
        c = root / "riscv32-esp-elf-addr2line"
        if c.exists(): return str(c)
    return None


def flamegraph_svg(symbol_counts: list[tuple[int, str]], out: Path):
    """Minimal flame-graph-ish SVG: one bar per symbol, width proportional to
    sample count. Not a true flame graph (no stack info from PC sampling
    alone); intent is at-a-glance visualization."""
    total = sum(c for c, _ in symbol_counts) or 1
    rows = symbol_counts[:40]
    h_per = 18
    w = 1200
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{len(rows)*h_per+20}" font-family="monospace" font-size="12">']
    for i, (cnt, sym) in enumerate(rows):
        bar = max(2, int(cnt / total * (w - 250)))
        pct = 100.0 * cnt / total
        sym_short = sym[:90].replace("<", "&lt;").replace(">", "&gt;").replace("&", "&amp;")
        svg.append(f'<rect x="240" y="{i*h_per+4}" width="{bar}" height="{h_per-4}" fill="#4a90d9"/>')
        svg.append(f'<text x="0" y="{i*h_per+16}" fill="#222">{cnt:>5} {pct:5.1f}%</text>')
        svg.append(f'<text x="244" y="{i*h_per+16}" fill="#fff">{sym_short}</text>')
    svg.append("</svg>")
    out.write_text("\n".join(svg))


# ---------------------------------------------------------------- scenarios --

class Scenario:
    """A simple imperative scenario interpreter. YAML or JSON list of steps:

        - press: page_forward
        - wait_refresh: 1
        - capture_frame: out=measurements/frames/page-{i:03d}.png
        - hold: { btn: confirm, ms: 800 }
        - mark: opening-book
        - sleep_ms: 100
        - profile_sample: { state: on, hz: 1000 }
        - profile_sample: { state: off }
        - dump_auto: on
        - assert_refresh_ms_lt: 800
    """

    def __init__(self, dev: Device, steps: list, ctx: Optional[dict] = None):
        self.dev = dev
        self.steps = steps
        self.ctx = ctx or {}
        self.frame_idx = 0

    def run(self):
        for step in self.steps:
            self._run_one(step)

    def _run_one(self, step):
        if isinstance(step, str):
            self.dev.send(step)
            return
        for op, arg in step.items():
            getattr(self, f"do_{op}")(arg)

    # primitives ------------------------------------------------------------
    def do_press(self, btn):
        self.dev.send(f"press {btn}")

    def do_release(self, btn):
        self.dev.send(f"release {btn}")

    def do_hold(self, arg):
        self.dev.send(f"hold {arg['btn']} {arg.get('ms', 200)}")

    def do_sleep_ms(self, ms):
        time.sleep(ms / 1000.0)

    def do_mark(self, label):
        self.dev.send(f"mark {label}")

    def do_dump_fb(self, _):
        self.dev.send("dump fb")

    def do_dump_auto(self, state):
        self.dev.send(f"dump auto {state}")

    def do_profile_sample(self, arg):
        if arg["state"] == "on":
            hz = arg.get("hz", 1000)
            self.dev.send(f"profile sample on {hz}")
        else:
            self.dev.send("profile sample off")

    def do_profile_mark(self, state):
        self.dev.send(f"profile mark {state}")

    def do_wait_refresh(self, n=1):
        target = len(self.dev.refreshes) + n
        deadline = time.time() + 30.0
        while len(self.dev.refreshes) < target and time.time() < deadline:
            time.sleep(0.02)
        if len(self.dev.refreshes) < target:
            raise TimeoutError(f"waited 30s for {n} refresh(es), got "
                               f"{len(self.dev.refreshes)-target+n}")

    def do_capture_frame(self, arg):
        # Wait for next frame after the most recent count, then save it.
        target = len(self.dev.frames) + 1
        deadline = time.time() + 30.0
        while len(self.dev.frames) < target and time.time() < deadline:
            time.sleep(0.05)
        if len(self.dev.frames) < target:
            raise TimeoutError("no frame captured in 30s; is dump_auto on?")
        meta, data = self.dev.frames[-1]
        if isinstance(arg, str):
            path_tpl = arg
            rotate = None
        else:
            path_tpl = arg["out"]
            rotate = arg.get("rotate")
        path = Path(path_tpl.format(i=self.frame_idx, ts=meta.ts_ms))
        path.parent.mkdir(parents=True, exist_ok=True)
        write_frame(meta, data, path, rotate_deg=rotate)
        self.frame_idx += 1


# ---------------------------------------------------------------- CLI -------

def _wait_alive(dev: 'Device', timeout: float = 5.0) -> bool:
    """Treat the device as alive if we either see READY or get a PONG to ping.
    Lets us connect to a device that's been running since before we attached."""
    if dev.ready.wait(timeout=0.5):
        return True
    # No fresh boot banner — probe with ping.
    n0 = len(dev.logs)
    dev.send("ping")
    deadline = time.time() + timeout
    while time.time() < deadline:
        for line in list(dev.logs)[n0:]:
            if line.startswith("PONG"):
                return True
        time.sleep(0.05)
    return False


def cmd_dump_fb(args):
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    if not _wait_alive(dev):
        raise SystemExit("device unresponsive (no READY, no PONG)")
    dev.send("dump fb")
    deadline = time.time() + 10
    while not dev.frames and time.time() < deadline:
        time.sleep(0.05)
    if not dev.frames:
        raise SystemExit("no frame received")
    meta, data = dev.frames[-1]
    out = Path(args.out)
    write_frame(meta, data, out, rotate_deg=args.rotate)
    dev.close()
    print(f"saved {out} ({meta.w}x{meta.h}, mode={meta.mode}, hash={meta.crc32:08x}, rotate={args.rotate if args.rotate is not None else DEFAULT_ROTATE_DEG})")


def cmd_scenario(args):
    import yaml
    steps = yaml.safe_load(Path(args.scenario).read_text())
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    if not _wait_alive(dev):
        raise SystemExit("device unresponsive (no READY, no PONG)")
    Scenario(dev, steps).run()
    dev.close()


def cmd_profile(args):
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    if not _wait_alive(dev):
        raise SystemExit("device unresponsive (no READY, no PONG)")
    dev.send(f"profile sample on {args.hz}")
    print(f"profiling for {args.duration} s...", file=sys.stderr)
    time.sleep(args.duration)
    dev.send("profile sample off")
    time.sleep(0.5)  # drain buffered samples
    dev.close()
    print(f"captured {len(dev.samples)} samples", file=sys.stderr)
    if not args.elf:
        out = Path(args.out or "profile.txt")
        out.write_text("\n".join(f"{pc:08x}" for pc in dev.samples))
        print(f"raw PCs at {out}; pass --elf to symbolicate")
        return
    syms = symbolicate(Path(args.elf), dev.samples)
    out = Path(args.out or "profile.svg")
    if out.suffix == ".svg":
        flamegraph_svg(syms, out)
    else:
        out.write_text("\n".join(f"{c}\t{s}" for c, s in syms))
    print(f"wrote {out}")


def _wait_log(dev: Device, ok_pred, fail_pred, timeout: float,
              log_start: int, err_start: int) -> tuple[bool, str]:
    """Poll dev.logs/dev.errors until ok_pred(line) or fail_pred(line) hits.
    Returns (ok, matched_line)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for line in list(dev.logs)[log_start:]:
            if ok_pred(line):
                return True, line
            if fail_pred(line):
                return False, line
        for line in list(dev.errors)[err_start:]:
            if fail_pred(line):
                return False, line
        time.sleep(0.05)
    return False, ""


def cmd_ls(args):
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    if not _wait_alive(dev):
        raise SystemExit("device unresponsive (no READY, no PONG)")
    n_logs, n_errs = len(dev.logs), len(dev.errors)
    dev.send(f"ls {args.path}")
    ok, matched = _wait_log(
        dev,
        ok_pred=lambda s: s.startswith("ls_end"),
        fail_pred=lambda s: "ls-failed" in s or "ls_diag" in s,
        timeout=args.timeout, log_start=n_logs, err_start=n_errs,
    )
    entries = []
    for line in list(dev.logs)[n_logs:]:
        if line.startswith("ls_entry "):
            kv = dict(re.findall(r"(\w+)=(\S+)", line))
            entries.append(kv)
    dev.close()
    if not ok:
        raise SystemExit(f"ls failed: {matched or 'timeout'}")
    for e in entries:
        marker = "d" if e.get("type") == "dir" else "-"
        print(f"{marker} {int(e.get('size', 0)):>10} {e.get('name', '?')}")


def cmd_rm(args):
    """Remove a file OR recursively remove a directory tree on-device."""
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    if not _wait_alive(dev):
        raise SystemExit("device unresponsive (no READY, no PONG)")
    n_logs, n_errs = len(dev.logs), len(dev.errors)
    dev.send(f"rm {args.path}")
    ok, matched = _wait_log(
        dev,
        ok_pred=lambda s: s.startswith("rm_done"),
        fail_pred=lambda s: "rm-failed" in s or "rm_diag" in s,
        timeout=args.timeout, log_start=n_logs, err_start=n_errs,
    )
    dev.close()
    if not ok:
        raise SystemExit(f"rm failed: {matched or 'timeout'}")
    print(f"rm ok: {args.path}")


def cmd_jbig2(args):
    """Decode-probe a JBIG2 file on-device. Verifies wiring end-to-end
    plus reports timing + heap delta for baseline / regression tracking."""
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    if not _wait_alive(dev):
        raise SystemExit("device unresponsive (no READY, no PONG)")
    n_logs, n_errs = len(dev.logs), len(dev.errors)
    dev.send(f"jbig2 {args.path}")
    ok, matched = _wait_log(
        dev,
        ok_pred=lambda s: s.startswith("jbig2_done"),
        fail_pred=lambda s: "jbig2-failed" in s or "jbig2_diag" in s,
        timeout=args.timeout, log_start=n_logs, err_start=n_errs,
    )
    stats = None
    for line in list(dev.logs)[n_logs:]:
        if line.startswith("jbig2 "):
            stats = dict(re.findall(r"(\w+)=(\S+)", line))
            break
    dev.close()
    if not ok or not stats:
        raise SystemExit(f"jbig2 failed: {matched or 'timeout'}")
    print(f"path:         {args.path}")
    print(f"  src bytes:  {int(stats.get('src_bytes', 0))}")
    print(f"  bmp bytes:  {int(stats.get('bmp_bytes', 0))}")
    print(f"  decode ms:  {int(stats.get('ms', 0))}")
    print(f"  heap: {stats.get('heap_before')} -> {stats.get('heap_after')} "
          f"(peak delta {stats.get('heap_delta')} B, "
          f"largest {stats.get('largest_before')} -> {stats.get('largest_after')})")
    print(f"  ok:         {stats.get('ok')}")


def cmd_df(args):
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    if not _wait_alive(dev):
        raise SystemExit("device unresponsive (no READY, no PONG)")
    n_logs, n_errs = len(dev.logs), len(dev.errors)
    dev.send(f"df {args.path}")
    ok, matched = _wait_log(
        dev,
        ok_pred=lambda s: s.startswith("df_done"),
        fail_pred=lambda s: "df-failed" in s or "df_diag" in s,
        timeout=args.timeout, log_start=n_logs, err_start=n_errs,
    )
    # Internal flash is several independent volumes (books / cache), and their
    # free space is deliberately not fungible — report every one the device
    # emits rather than only the first.
    volumes = []
    for line in list(dev.logs)[n_logs:]:
        if line.startswith("df "):
            volumes.append(dict(re.findall(r"(\w+)=(\S+)", line)))
    dev.close()
    if not ok or not volumes:
        raise SystemExit(f"df failed: {matched or 'timeout'}")

    def kb(n):
        return f"{n/1024:.1f} KB" if n < 1024*1024 else f"{n/(1024*1024):.2f} MB"

    for stats in volumes:
        total = int(stats.get("total", 0))
        used = int(stats.get("used", 0))
        free = int(stats.get("free", 0))
        pct = (used * 100 / total) if total else 0
        print(f"filesystem: {stats.get('fs', '?')}")
        print(f"  total: {kb(total)}  ({total} bytes)")
        print(f"  used:  {kb(used)}  ({used} bytes, {pct:.1f}%)")
        print(f"  free:  {kb(free)}  ({free} bytes)")


def cmd_get(args):
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    if not _wait_alive(dev):
        raise SystemExit("device unresponsive (no READY, no PONG)")
    n_logs, n_errs, n_files = len(dev.logs), len(dev.errors), len(dev.files)
    dev.send(f"read {args.path}")
    ok, matched = _wait_log(
        dev,
        ok_pred=lambda s: s.startswith("read_done"),
        fail_pred=lambda s: "read-failed" in s or "read_diag" in s,
        timeout=args.timeout, log_start=n_logs, err_start=n_errs,
    )
    if not ok:
        dev.close()
        raise SystemExit(f"read failed: {matched or 'timeout'}")
    # The R_FILE handler stashed the payload before read_done arrived.
    if len(dev.files) <= n_files:
        dev.close()
        raise SystemExit("read_done fired but no R_FILE block captured")
    _path, data = dev.files[-1]
    out = Path(args.out) if args.out else Path(Path(args.path).name)
    out.write_bytes(data)
    dev.close()
    print(f"saved {out} ({len(data)} bytes from {args.path})")


def cmd_put(args):
    src = Path(args.src)
    if not src.is_file():
        raise SystemExit(f"source not readable: {src}")
    data = src.read_bytes()
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    if not _wait_alive(dev):
        raise SystemExit("device unresponsive (no READY, no PONG)")
    n_logs, n_errs = len(dev.logs), len(dev.errors)
    dev.send(f"write {args.dest} {len(data)}")
    # Wait for write_ready before streaming the payload.
    ok, matched = _wait_log(
        dev,
        ok_pred=lambda s: s.startswith("write_ready"),
        fail_pred=lambda s: "no-write-callback" in s or "write-failed" in s,
        timeout=args.timeout, log_start=n_logs, err_start=n_errs,
    )
    if not ok:
        dev.close()
        raise SystemExit(f"write not accepted: {matched or 'timeout'}")
    n_logs2, n_errs2 = len(dev.logs), len(dev.errors)
    dev.send_bytes(data)
    ok, matched = _wait_log(
        dev,
        ok_pred=lambda s: s.startswith("write_done"),
        fail_pred=lambda s: "write-failed" in s or "write_diag" in s,
        timeout=args.timeout, log_start=n_logs2, err_start=n_errs2,
    )
    dev.close()
    if not ok:
        raise SystemExit(f"write failed: {matched or 'timeout'}")
    print(f"wrote {args.dest} ({len(data)} bytes)")


def cmd_watch(args):
    dev = Device(args.port, args.baud, log_dir=args.log_dir)
    print(f"connected to {args.port}; ctrl-c to quit")
    try:
        while True:
            time.sleep(0.5)
            while dev.logs:
                print("L:", dev.logs.popleft())
            while dev.errors:
                print("E:", dev.errors.popleft(), file=sys.stderr)
    except KeyboardInterrupt:
        pass
    finally:
        dev.close()


def cmd_make_video(args):
    out = Path(args.out) if args.out else (
        VIDEO_ROOT / "raw" / f"{args.fork or 'unknown'}__{args.scenario or 'capture'}__"
        f"{args.profile or 'default'}__{_ts_slug()}"
        f"{('__' + args.tag) if args.tag else ''}.mp4")
    out.parent.mkdir(parents=True, exist_ok=True)
    make_video(Path(args.frames), out,
               fps=args.fps, realtime=args.realtime, last_hold_s=args.last_hold)
    print(f"wrote {out}")


def cmd_compare(args):
    """Stitch N raw captures into a side-by-side / stacked montage with labels."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("Need ffmpeg in PATH")
    inputs = []
    for spec in args.inputs:
        p = Path(spec)
        if p.exists():
            inputs.append(p); continue
        # Treat as glob within .videos/raw/
        matches = sorted((VIDEO_ROOT / "raw").glob(spec))
        if matches:
            inputs.append(matches[-1])  # newest
        else:
            raise SystemExit(f"no match for input '{spec}' "
                             f"(searched .videos/raw/ and as literal path)")
    if not inputs:
        raise SystemExit("compare needs at least one --inputs entry")

    out = Path(args.out) if args.out else (
        VIDEO_ROOT / "compare" / f"{args.slug or 'compare'}__{_ts_slug()}.mp4")
    out.parent.mkdir(parents=True, exist_ok=True)

    # Build label per input from filename (strip extension and __<timestamp>__).
    def label_of(p: Path) -> str:
        s = p.stem
        # Drop trailing timestamp segment (T-separator) for readability
        return re.sub(r"__\d{4}-\d{2}-\d{2}T[\d-]+(__.*)?$", r"\1", s)

    n = len(inputs)
    layout = args.layout
    if layout == "grid" and n != 4:
        raise SystemExit(f"grid layout needs exactly 4 inputs (got {n})")
    if layout in ("hstack", "vstack") and n < 2:
        raise SystemExit(f"{layout} needs >=2 inputs (got {n})")

    # ffmpeg filter graph: drawtext overlay per input, then stack.
    in_args = []
    for i, p in enumerate(inputs):
        in_args += ["-i", str(p)]
    label_filters = []
    for i, p in enumerate(inputs):
        lbl = label_of(p).replace("'", "'\\''").replace(":", "\\:")
        label_filters.append(
            f"[{i}:v]drawtext=text='{lbl}':x=10:y=10:fontsize=24:"
            f"fontcolor=white:box=1:boxcolor=black@0.6:boxborderw=6[v{i}]"
        )
    if layout == "hstack":
        stack_input = "".join(f"[v{i}]" for i in range(n))
        stack_filter = f"{stack_input}hstack=inputs={n}[out]"
    elif layout == "vstack":
        stack_input = "".join(f"[v{i}]" for i in range(n))
        stack_filter = f"{stack_input}vstack=inputs={n}[out]"
    else:  # grid (4)
        stack_filter = (
            "[v0][v1]hstack=inputs=2[top];"
            "[v2][v3]hstack=inputs=2[bot];"
            "[top][bot]vstack=inputs=2[out]"
        )
    fcomplex = ";".join(label_filters + [stack_filter])
    cmd = ["ffmpeg", "-y", *in_args, "-filter_complex", fcomplex,
           "-map", "[out]", "-pix_fmt", "yuv420p", str(out)]
    subprocess.run(cmd, check=True)
    print(f"wrote {out}")


def main():
    ap = argparse.ArgumentParser(description="Xtenia X4 dev-harness host driver")
    # Prefer the stable /dev/xteink symlink installed by 99-xtenia-x4.rules;
    # fall back to /dev/ttyACM0 if the udev rule hasn't been installed yet.
    default_port = os.environ.get(
        "XTENIA_PORT",
        "/dev/xteink" if Path("/dev/xteink").exists() else "/dev/ttyACM0",
    )
    ap.add_argument("--port", default=default_port)
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--log-dir", type=Path,
                    default=Path("measurements/logs"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("dump-fb", help="capture a single framebuffer")
    p.add_argument("--out", required=True)
    p.add_argument("--rotate", type=int, default=None,
                   choices=[0, 90, 180, 270],
                   help=f"rotate captured fb CW by this many degrees before "
                        f"saving (default {DEFAULT_ROTATE_DEG}, override via "
                        f"XTENIA_FRAME_ROTATE env var). Set 0 to view the raw "
                        f"landscape framebuffer as the device stores it.")
    p.set_defaults(func=cmd_dump_fb)

    p = sub.add_parser("scenario", help="run a YAML scenario file")
    p.add_argument("scenario")
    p.set_defaults(func=cmd_scenario)

    p = sub.add_parser("profile", help="sample-profile for N seconds")
    p.add_argument("--duration", type=float, default=10.0)
    p.add_argument("--hz", type=int, default=1000)
    p.add_argument("--elf", default=None)
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_profile)

    p = sub.add_parser("watch", help="passively stream device logs")
    p.set_defaults(func=cmd_watch)

    # File I/O over the harness. Prefix a path with `lfs:` to target internal
    # flash (LittleFS); bare paths hit SD.
    p = sub.add_parser("ls", help="list a directory on the device")
    p.add_argument("path", nargs="?", default="/",
                   help="path (default /); prefix with `lfs:` for internal flash")
    p.add_argument("--timeout", type=float, default=5.0)
    p.set_defaults(func=cmd_ls)

    p = sub.add_parser("get", help="pull a file off the device")
    p.add_argument("path", help="device path (prefix `lfs:` for internal flash)")
    p.add_argument("--out", default=None, help="local destination (default: basename in cwd)")
    p.add_argument("--timeout", type=float, default=30.0)
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("put", help="push a local file onto the device")
    p.add_argument("src", help="local file")
    p.add_argument("dest", help="device path (prefix `lfs:` for internal flash)")
    p.add_argument("--timeout", type=float, default=60.0)
    p.set_defaults(func=cmd_put)

    p = sub.add_parser("rm", help="remove a file OR recursively remove a directory tree on-device")
    p.add_argument("path", help="device path (prefix `lfs:` for internal flash)")
    p.add_argument("--timeout", type=float, default=15.0)
    p.set_defaults(func=cmd_rm)

    p = sub.add_parser("jbig2", help="decode-probe a JBIG2 file on-device (verifiable reward test for the decoder)")
    p.add_argument("path", help="device path to the .jb2 file (typically lfs:/probes/foo.jb2)")
    p.add_argument("--timeout", type=float, default=30.0)
    p.set_defaults(func=cmd_jbig2)

    p = sub.add_parser("df", help="show filesystem total/used/free bytes")
    p.add_argument("path", nargs="?", default="lfs:",
                   help="filesystem selector (default lfs:); SD not reported yet")
    p.add_argument("--timeout", type=float, default=5.0)
    p.set_defaults(func=cmd_df)

    p = sub.add_parser("make-video", help="ffmpeg captured PNGs into MP4")
    p.add_argument("--frames", default=str(FRAME_ROOT))
    p.add_argument("--out", default=None,
                   help=f"output MP4. If omitted, writes to "
                        f".videos/raw/<fork>__<scenario>__<profile>__<ts>.mp4")
    p.add_argument("--fork", default=None,
                   help="fork name for filename when --out is auto-derived")
    p.add_argument("--scenario", default=None,
                   help="scenario name for filename when --out is auto-derived")
    p.add_argument("--profile", default=None,
                   help="hyperparameter profile name (balanced/responsive/etc) "
                        "for filename when --out is auto-derived")
    p.add_argument("--tag", default=None,
                   help="optional free-form tag appended to filename")
    p.add_argument("--fps", type=float, default=1.0,
                   help="fixed fps when not in realtime mode (default 1.0)")
    p.add_argument("--realtime", action="store_true",
                   help="hold each frame for the wallclock gap to the next "
                        "capture; reflects total device latency, not just "
                        "refresh time. Recommended for cross-fork comparison")
    p.add_argument("--last-hold", type=float, default=1.0,
                   help="seconds to hold the final frame in realtime mode")
    p.set_defaults(func=cmd_make_video)

    p = sub.add_parser("compare",
                       help="stitch N raw captures into a labeled montage "
                            "(hstack/vstack/grid)")
    p.add_argument("--inputs", nargs="+", required=True,
                   help="paths or globs (resolved against .videos/raw/, "
                        "newest match wins per glob)")
    p.add_argument("--layout", choices=("hstack", "vstack", "grid"),
                   default="hstack")
    p.add_argument("--slug", default=None,
                   help="filename slug for auto-derived --out path")
    p.add_argument("--out", default=None,
                   help="output MP4. If omitted, writes to "
                        ".videos/compare/<slug>__<ts>.mp4")
    p.set_defaults(func=cmd_compare)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
