#!/usr/bin/env python3
"""Tests for reader_soak's page classification.

The bug these guard against is the one that made page_through.py report a
clean run while the reader was frozen: a page turn that changes nothing on
screen must not be scored as success.

Run: python3 tools/host-harness/test_reader_soak.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reader_soak import (  # noqa: E402
    LAYOUT_GUARD_MIN, PageObservation, classify, parse_fragmentation,
    parse_layout_guard_block, summarize,
)

failures = []


def check(cond: bool, label: str):
    print(("ok  " if cond else "FAIL") + f" {label}")
    if not cond:
        failures.append(label)


def obs(i, crc=None, free=None, largest=None, errors=None, saw_turn=True):
    return PageObservation(i, saw_turn, crc, free, largest, errors or [])


def main() -> int:
    # --- log line parsing ---------------------------------------------------
    # The number is the largest FREE BLOCK the guard saw, not a request size.
    check(parse_layout_guard_block(
        "[116081] [ERR] [HTML_PARSER] Insufficient memory for layout (9716 bytes)") == 9716,
        "parses the block the layout guard observed")
    check(parse_layout_guard_block("[INF] [MAIN] all good") is None,
          "unrelated line yields no guard block")
    check(LAYOUT_GUARD_MIN == 10240,
          "guard threshold matches ChapterHtmlSlimParser.h (8192 + 2048)")
    check(parse_fragmentation(
        "[ERR] [RDR_ASYNC] Aborting job: heap fragmented (largest=7156 free=30528)")
        == (7156, 30528), "parses largest/free from an abort line")
    check(parse_fragmentation("nothing here") is None,
          "unrelated line yields no fragmentation figures")

    # --- the regression that motivated this tool ----------------------------
    # Distinct CRCs with no errors: a genuinely working run.
    v = classify([obs(0, "aaa"), obs(1, "bbb"), obs(2, "ccc")])
    check([x.status for x in v] == ["ok", "ok", "ok"], "changing frames are ok")

    # Same CRC repeated and NO error logged. page_through.py called this "ok".
    v = classify([obs(0, "aaa"), obs(1, "aaa"), obs(2, "aaa")])
    check([x.status for x in v] == ["ok", "stuck", "stuck"],
          "an unchanged frame is stuck, even with a silent log")

    # First page has no predecessor, so it can never be stuck.
    v = classify([obs(0, "aaa")])
    check(v[0].status == "ok", "the first page is never stuck")

    # --- explicit failures --------------------------------------------------
    v = classify([obs(0, "aaa"),
                  obs(1, "bbb", errors=["[ERR] [READER] Failed to load page"])])
    check(v[1].status == "failed", "an explicit failure is reported even if the frame changed")

    # failed outranks stuck when both are true, which is the common real case.
    v = classify([obs(0, "aaa"),
                  obs(1, "aaa", errors=["[ERR] [RDR_ASYNC] Aborting job: heap fragmented"])])
    check(v[1].status == "failed", "explicit failure outranks stuck")

    # A warning that is not a known failure pattern must not fail the page.
    v = classify([obs(0, "aaa"), obs(1, "bbb", errors=["[WRN] [FONT] fallback glyph"])])
    check(v[1].status == "ok", "an unrelated warning does not fail a page")

    # --- unknowable change --------------------------------------------------
    # Without capture there are no CRCs; absence of change cannot be detected,
    # so nothing may be called stuck.
    v = classify([obs(0), obs(1), obs(2)])
    check([x.status for x in v] == ["ok", "ok", "ok"],
          "no CRC means stuck is unknowable, not assumed")

    # A gap in capture must not make the next page compare against nothing.
    v = classify([obs(0, "aaa"), obs(1, None), obs(2, "aaa")])
    check(v[2].status == "stuck",
          "a capture gap still compares against the last known frame")

    # --- no-input: the regression this tool itself shipped with -------------
    # An early run scored 18 pages as "stuck" while the device was sitting in
    # the table of contents. The presses were delivered but the reader never
    # saw them, so no render verdict was warranted at all.
    v = classify([obs(0, "aaa"), obs(1, "aaa", saw_turn=False),
                  obs(2, "aaa", saw_turn=False)])
    check([x.status for x in v] == ["ok", "no-input", "no-input"],
          "presses the reader never saw are no-input, not stuck")

    # no-input wins even when an error happened to be logged in the window,
    # because the error cannot be attributed to a turn that did not occur.
    v = classify([obs(0, "aaa", saw_turn=False,
                      errors=["[ERR] [RDR_ASYNC] Aborting job: heap fragmented"])])
    check(v[0].status == "no-input", "no-input outranks an unattributable error")

    # A real stuck page still reports as stuck: the turn WAS accepted.
    v = classify([obs(0, "aaa"), obs(1, "aaa", saw_turn=True)])
    check(v[1].status == "stuck", "an accepted turn with an unchanged frame is stuck")

    s = summarize(classify([obs(0, "aaa"), obs(1, "aaa", saw_turn=False)]))
    check(s["no_input"] == 1 and s["stuck"] == 0, "no-input counted separately from stuck")

    # --- allocation reporting -----------------------------------------------
    # The worst moment on the page is the SMALLEST block seen, so that is what
    # gets reported — taking the max would understate how bad it got.
    v = classify([obs(0, "aaa", errors=[
        "Insufficient memory for layout (7156 bytes)",
        "Insufficient memory for layout (9204 bytes)"])])
    check(v[0].guard_block == 7156, "reports the smallest guard block on a page")
    check(v[0].guard_block < LAYOUT_GUARD_MIN,
          "a reported guard block is by definition below the threshold")

    # --- summary ------------------------------------------------------------
    s = summarize(classify([
        obs(0, "aaa", free=120000, largest=110000),
        obs(1, "bbb", free=60000, largest=40000),
        obs(2, "bbb", free=30528, largest=7156,
            errors=["Insufficient memory for layout (9204 bytes)"]),
    ]))
    check(s["pages"] == 3 and s["ok"] == 2 and s["failed"] == 1, "counts roll up")
    check(s["first_bad"] == 2, "first_bad points at the first non-ok page")
    check(s["free_first"] == 120000 and s["free_last"] == 30528, "heap trajectory captured")
    check(s["largest_first"] == 110000 and s["largest_last"] == 7156,
          "largest-block trajectory captured")
    check(s["worst_guard_block"] == 9204, "worst guard block surfaced")
    check(s["layout_guard_min"] == LAYOUT_GUARD_MIN, "threshold reported for context")

    s = summarize(classify([obs(0, "aaa"), obs(1, "bbb")]))
    check(s["first_bad"] is None, "a clean run has no first_bad")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
