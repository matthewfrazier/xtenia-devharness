#!/usr/bin/env python3
"""Tests for verify_library's expectation of what the file browser shows.

These mirror FileListState::isHidden / isSupportedFile and FsHelpers'
HIDDEN_FS_ITEMS. If the firmware's rules change, these fail and say so, which
is the point: a silently drifted expectation would report phantom missing
books, or worse, hide a real one.

Run: python3 tools/host-harness/test_verify_library.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_library import (  # noqa: E402
    expected_entries, is_hidden, is_supported_file, parse_ls,
)

failures = []


def check(cond: bool, label: str):
    print(("ok  " if cond else "FAIL") + f" {label}")
    if not cond:
        failures.append(label)


def main() -> int:
    # --- harness ls parsing -------------------------------------------------
    listing = parse_ls(
        "d          0 config\n"
        "-     391345 achilles.epub\n"
        "-      68277 tables.epub\n"
        "-    3366341 cityash.epub\n")
    check(listing == [("config", True), ("achilles.epub", False),
                      ("tables.epub", False), ("cityash.epub", False)],
          "parses harness ls rows into (name, is_dir)")
    check(parse_ls("") == [], "empty listing parses to nothing")
    check(parse_ls("total 4\ngarbage line\n") == [],
          "non-row output is ignored rather than mis-parsed")
    check(parse_ls("-     123 name with spaces.epub\n")
          == [("name with spaces.epub", False)], "filenames may contain spaces")

    # --- hidden rules -------------------------------------------------------
    check(is_hidden(".hidden"), "dotfiles are hidden")
    check(is_hidden("config"), "the firmware's own config dir is hidden")
    check(is_hidden("System Volume Information"), "Windows volume metadata is hidden")
    check(is_hidden("LOST.DIR") and is_hidden("$RECYCLE.BIN"), "recovery dirs are hidden")
    check(is_hidden("XTCache") and is_hidden("sleep"), "firmware working dirs are hidden")
    check(is_hidden("FOUND.000"), "chkdsk FOUND.### dirs are hidden")
    check(not is_hidden("achilles.epub"), "an ordinary book is not hidden")
    check(not is_hidden("configuration.epub"),
          "a name merely starting with a hidden name is not hidden")

    # --- supported extensions -----------------------------------------------
    for ext in ("epub", "txt", "md", "markdown", "fb2", "html", "htm",
                "xtc", "xtch", "xtg", "xth"):
        check(is_supported_file(f"book.{ext}"), f".{ext} is a supported book")
    check(is_supported_file("BOOK.EPUB"), "extension match is case-insensitive")
    check(not is_supported_file("cover.jpg"), "an image is not a book")
    check(not is_supported_file("README"), "an extensionless file is not a book")
    check(is_supported_file("my.book.epub"), "only the final extension counts")

    # --- the whole expectation ----------------------------------------------
    # The real card after the corpus push: config is hidden, three books show.
    exp = expected_entries([("config", True), ("achilles.epub", False),
                            ("tables.epub", False), ("cityash.epub", False)])
    check(exp == ["achilles.epub", "cityash.epub", "tables.epub"],
          "three books visible, config hidden, sorted")

    # Directories that are not hidden DO show — the browser is navigable.
    exp = expected_entries([("Fiction", True), ("a.epub", False)])
    check(exp == ["a.epub", "Fiction"], "visible subdirectories are listed too")

    # Non-book files must not inflate the expectation, or a correct device
    # would be reported as missing books.
    exp = expected_entries([("cover.jpg", False), ("notes.pdf", False),
                            ("a.epub", False)])
    check(exp == ["a.epub"], "unsupported files are excluded from the expectation")

    check(expected_entries([]) == [], "an empty card expects an empty library")
    check(expected_entries([("config", True)]) == [],
          "a card holding only hidden items expects an empty library")

    # Sorting is case-insensitive, matching the on-screen order.
    exp = expected_entries([("zebra.epub", False), ("Apple.epub", False)])
    check(exp == ["Apple.epub", "zebra.epub"], "sort is case-insensitive")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
