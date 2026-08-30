#!/usr/bin/env python3
"""Page through a book and correlate every turn with heap state.

Written to chase issue #8 ("Failed to load page" on most pages of most EPUBs).
page_through.py could not see the real failure: it looked for an error string,
and the reader does not always print one. It aborts the render job and leaves
the *previous* frame on screen, so the device looks like it is working while
the page number never advances.

So a page turn is judged by what actually changed, not by what was logged:

  no-input — the reader logged no page-turn for the press. The tool is not in
             the reader (blind button navigation drifts) or the UI is wedged.
             This is deliberately NOT called a render failure: an early
             version scored 18 such pages as "stuck" while the device was
             sitting in the table of contents, which is a confident wrong
             answer rather than a missing one.
  stuck    — the reader accepted the turn and the framebuffer CRC did not
             change. The turn happened and rendered nothing new. A real bug.
  failed   — the reader logged an explicit render/load failure.
  ok       — the turn was accepted, the frame changed, nothing complained.

Alongside that it records free heap and largest contiguous block per turn,
because the observed cause is fragmentation rather than exhaustion. The parser
refuses to lay out a section unless one contiguous block of
MIN_LAYOUT_FREE_HEAP (10240 B) is available, so a heap with 20 KB free in
7 KB pieces fails the check while looking healthy by total-free. The report
pairs the block the guard actually saw against the block it demands, which is
the comparison that makes the failure legible.

Note that failures concentrate on a book's FIRST open, while the page cache is
being built; once cached, paging the same book is clean. Reproducing means
clearing the book's cache dir under lfs:/cache/ first.

Usage:
  reader_soak.py --index 0 --pages 20 --capture-dir /tmp/shots
  reader_soak.py --index 0 --pages 20 --capture-dir /tmp/shots --json out.json
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from xtenia_harness import DEFAULT_ROTATE_DEG, Device, write_frame  # noqa: E402

# Explicit "this page did not render" signals from ReaderState / the cache.
FAIL_PATTERNS = (
    "Failed to load page",
    "Failed to open content",
    "Memory error",
    "Page load error",
    "OOM during create",
    "Aborting job",
    "Insufficient memory",
)

# State markers the firmware logs on entry (HomeState/FileListState/ReaderState).
MARK_HOME = "[HOME] Entering"
MARK_FILELIST = "[FILELIST] Entering"
MARK_READER = "[READER] Entering with path:"
STATE_ENTER_MARKS = (MARK_HOME, MARK_FILELIST, MARK_READER)
# ReaderState logs this for every accepted page turn. Its absence means the
# press never reached the reader.
MARK_PAGE_TURN = "page-turn"

# "[HTML_PARSER] Insufficient memory for layout (9204 bytes)" -> 9204.
# NOTE the number is the LARGEST FREE BLOCK the parser observed, not a
# requested size: ChapterHtmlSlimParser::makePages refuses to lay out when
# heap_caps_get_largest_free_block() < MIN_LAYOUT_FREE_HEAP. Reading it as an
# allocation request inverts the story.
GUARD_RE = re.compile(r"Insufficient memory for layout \((\d+) bytes\)")
# ChapterHtmlSlimParser.h: MIN_FREE_HEAP (8192) + 2048.
LAYOUT_GUARD_MIN = 10240
# "Aborting job: heap fragmented (largest=7156 free=30528)"
FRAG_RE = re.compile(r"heap fragmented \(largest=(\d+) free=(\d+)\)")


class NavigationError(RuntimeError):
    """The device did not reach the screen the tool needs."""


@dataclasses.dataclass
class PageObservation:
    """One page turn: what the reader did, what the screen did, heap state."""
    index: int
    saw_turn: bool = True
    crc: str | None = None
    free: int | None = None
    largest: int | None = None
    errors: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class PageVerdict:
    index: int
    status: str  # ok | stuck | failed | no-input
    crc: str | None
    free: int | None
    largest: int | None
    guard_block: int | None  # largest free block when the layout guard refused
    errors: list[str]


def parse_layout_guard_block(line: str) -> int | None:
    """Largest free block the layout guard saw when it refused, if reported.

    Compare against LAYOUT_GUARD_MIN: the layout is refused pre-emptively, so
    this is how close the heap came to being usable, not a failed malloc.
    """
    m = GUARD_RE.search(line)
    return int(m.group(1)) if m else None


def parse_fragmentation(line: str) -> tuple[int, int] | None:
    """(largest, free) from an abort line, if this line reports them."""
    m = FRAG_RE.search(line)
    return (int(m.group(1)), int(m.group(2))) if m else None


def classify(observations: list[PageObservation]) -> list[PageVerdict]:
    """Judge each turn.

    Order matters. `no-input` is checked before anything else: if the reader
    never saw the press, neither the frame nor the log says anything about
    rendering, so no render verdict may be inferred. `failed` then outranks
    `stuck`, since a logged reason is more informative than an unchanged
    frame, and in practice the two occur together.
    """
    verdicts: list[PageVerdict] = []
    prev_crc: str | None = None
    for obs in observations:
        # Smallest observed block is the worst moment on the page.
        guard_block = min(
            (b for b in (parse_layout_guard_block(e) for e in obs.errors) if b is not None),
            default=None,
        )
        explicit = any(p in e for e in obs.errors for p in FAIL_PATTERNS)
        # A None CRC means capture was off, so absence of change is unknowable.
        stuck = obs.crc is not None and prev_crc is not None and obs.crc == prev_crc

        if not obs.saw_turn:
            status = "no-input"
        elif explicit:
            status = "failed"
        elif stuck:
            status = "stuck"
        else:
            status = "ok"

        verdicts.append(PageVerdict(obs.index, status, obs.crc, obs.free,
                                    obs.largest, guard_block, obs.errors))
        if obs.crc is not None:
            prev_crc = obs.crc
    return verdicts


def summarize(verdicts: list[PageVerdict]) -> dict:
    """Roll verdicts up, including the heap trajectory across the run.

    `first_bad` is the interesting number: how many pages the reader managed
    before the heap stopped being able to satisfy a layout.
    """
    heaps = [(v.free, v.largest) for v in verdicts if v.free is not None]
    blocks = [v.guard_block for v in verdicts if v.guard_block is not None]
    bad = [v for v in verdicts if v.status != "ok"]
    return {
        "pages": len(verdicts),
        "ok": sum(1 for v in verdicts if v.status == "ok"),
        "stuck": sum(1 for v in verdicts if v.status == "stuck"),
        "failed": sum(1 for v in verdicts if v.status == "failed"),
        "no_input": sum(1 for v in verdicts if v.status == "no-input"),
        "first_bad": bad[0].index if bad else None,
        "free_first": heaps[0][0] if heaps else None,
        "free_last": heaps[-1][0] if heaps else None,
        "largest_first": heaps[0][1] if heaps else None,
        "largest_last": heaps[-1][1] if heaps else None,
        "layout_guard_min": LAYOUT_GUARD_MIN,
        "worst_guard_block": min(blocks) if blocks else None,
    }


# ------------------------------------------------------------------ device --

def press(dev: Device, btn: str, settle: float = 1.2) -> list[str]:
    """Press, release, settle. Returns the log lines the press produced.

    Press and release must land in different device milliseconds or the input
    manager, which samples button state once per loop, sees the button already
    released and emits no ButtonPress at all.
    """
    n = len(dev.logs)
    dev.send(f"press {btn}")
    time.sleep(0.35)
    dev.send(f"release {btn}")
    time.sleep(settle)
    return list(dev.logs)[n:]


def go_home(dev: Device, max_presses: int = 8) -> None:
    """Press back until the firmware reports it entered Home.

    `back` is not a strict "up": at Home with a book open it re-enters the
    Reader, so Home and Reader toggle. A fixed number of presses therefore
    lands on whichever side of the toggle the parity happens to select. That
    is how an earlier version of this tool ended up in the table of contents,
    paged it 20 times, and reported a stuck reader.
    """
    quiet = 0
    for _ in range(max_presses):
        fresh = press(dev, "back", 0.8)
        if any(MARK_HOME in l for l in fresh):
            return
        if any(m in l for l in fresh for m in STATE_ENTER_MARKS):
            quiet = 0
        else:
            # No state change at all: there is nothing above Home to back out
            # of, so this is Home with no book open and nothing to log.
            quiet += 1
            if quiet >= 2:
                return
    raise NavigationError("could not reach the home screen")


def open_book(dev: Device, index: int, open_wait: float) -> str:
    """Navigate home -> file list -> book, verifying each step.

    Every step is asserted against the firmware's own state-entry logging,
    because the device resumes into the reader on boot and a run that assumes
    it starts at home otherwise measures the wrong screen in silence.
    """
    go_home(dev)
    time.sleep(1.0)

    fresh = press(dev, "confirm", 2.5)
    if not any(MARK_FILELIST in l for l in fresh):
        raise NavigationError(
            "expected the file list after confirm at home; got:\n  "
            + "\n  ".join(fresh[:10]))

    for _ in range(index):
        press(dev, "down", 0.6)

    # Anchor the search at the press. Scanning a trailing window instead would
    # happily match the reader entry that go_home's own Home/Reader toggle
    # produced moments earlier, and report a book as open that never opened.
    mark = len(dev.logs)
    press(dev, "confirm", 3.0)
    time.sleep(open_wait)
    fresh = list(dev.logs)[mark:]
    entry = next((l for l in fresh if MARK_READER in l), None)
    if entry is None:
        raise NavigationError(
            f"book at index {index} did not open into the reader; last lines:\n  "
            + "\n  ".join(fresh[-10:]))
    return entry.split(MARK_READER, 1)[1].strip()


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


def latest_heap(dev: Device) -> tuple[int | None, int | None]:
    """Most recent H: telemetry, or (None, None) if none seen yet."""
    if not dev.heap:
        return None, None
    h = dev.heap[-1]
    return h.get("free"), h.get("largest")


def run(dev: Device, args) -> list[PageObservation]:
    path = open_book(dev, args.index, args.open_wait)
    free, largest = latest_heap(dev)
    print(f"opened index {args.index}: {path}")
    print(f"  heap after open: free={free} largest={largest}")

    observations: list[PageObservation] = []
    for i in range(args.pages):
        fresh = press(dev, "right", args.page_wait)
        saw_turn = any(MARK_PAGE_TURN in l for l in fresh)

        crc = None
        if args.capture_dir:
            crc = capture(dev, args.capture_dir / f"page-{i:02d}.png", args.rotate)
        free, largest = latest_heap(dev)
        errors = [l for l in fresh if "[ERR]" in l or "[WRN]" in l]
        observations.append(PageObservation(i, saw_turn, crc, free, largest, errors))
    return observations


def report(verdicts: list[PageVerdict], summary: dict) -> None:
    for v in verdicts:
        heap = f"free={v.free} largest={v.largest}" if v.free is not None else ""
        want = (f" guard_block={v.guard_block}/{LAYOUT_GUARD_MIN}"
                if v.guard_block else "")
        print(f"  page {v.index:2d}: {v.status:8} crc={v.crc} {heap}{want}")
        for e in v.errors[:3]:
            print(f"          {e}")
        if len(v.errors) > 3:
            print(f"          ... {len(v.errors) - 3} more")

    print(f"\n{summary['ok']}/{summary['pages']} ok, {summary['stuck']} stuck, "
          f"{summary['failed']} failed, {summary['no_input']} no-input")
    if summary["no_input"]:
        print("no-input pages mean the reader never saw the press — "
              "check the tool is in the reader, not the verdicts.")
    if summary["first_bad"] is not None:
        print(f"first bad page: {summary['first_bad']}")
    print(f"heap free    {summary['free_first']} -> {summary['free_last']}")
    print(f"heap largest {summary['largest_first']} -> {summary['largest_last']}")
    if summary["worst_guard_block"]:
        short = LAYOUT_GUARD_MIN - summary["worst_guard_block"]
        print(f"layout guard: needs a {LAYOUT_GUARD_MIN} B contiguous block, "
              f"smallest seen {summary['worst_guard_block']} B (short by {short} B)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="/dev/ttyACM0")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--index", type=int, required=True, help="0-based row in the file list")
    ap.add_argument("--pages", type=int, default=20)
    ap.add_argument("--open-wait", type=float, default=25.0)
    ap.add_argument("--page-wait", type=float, default=4.0)
    ap.add_argument("--capture-dir", type=Path, default=None)
    ap.add_argument("--rotate", type=int, default=DEFAULT_ROTATE_DEG)
    ap.add_argument("--json", type=Path, default=None, help="write the full record here")
    args = ap.parse_args()

    if args.capture_dir is None:
        print("note: without --capture-dir stuck pages cannot be detected",
              file=sys.stderr)

    dev = Device(args.port, args.baud)
    try:
        observations = run(dev, args)
    except NavigationError as e:
        print(f"navigation failed: {e}", file=sys.stderr)
        return 2
    finally:
        dev.close()

    verdicts = classify(observations)
    summary = summarize(verdicts)
    report(verdicts, summary)

    if args.json:
        args.json.write_text(json.dumps(
            {"summary": summary,
             "pages": [dataclasses.asdict(v) for v in verdicts]}, indent=2))
        print(f"wrote {args.json}")

    return 1 if summary["ok"] != summary["pages"] else 0


if __name__ == "__main__":
    sys.exit(main())
