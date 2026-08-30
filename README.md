# xtenia-devharness

Instrumentation for driving Xteink X4 (ESP32-C3) e-reader firmware over USB-CDC:
synthetic button injection, framebuffer capture, filesystem access, and
PC-sampling profiling — so firmware behaviour can be measured and regression
tested without a human pressing buttons and squinting at e-ink.

It is two halves that speak one protocol:

| | |
|---|---|
| `firmware-lib/xtenia-devharness/` | PlatformIO library linked into a `dev_harness` build |
| `host-harness/` | Python driver and the diagnostics built on it |
| `patches/INTEGRATION.md` | the three integration points each firmware fork needs |
| `PROTOCOL.md` | the wire protocol between them |

Used against three forks of the same reader lineage — snapix, papyrix-reader,
and crosspoint-reader — which is why it lives in its own repository rather
than being vendored into any one of them.

## Firmware side

Add the library, define a `dev_harness` environment, and wire the four hooks
described in `patches/INTEGRATION.md`:

```ini
[env:dev_harness]
build_flags = -DXTENIA_DEV_HARNESS=1
lib_deps    = https://github.com/matthewfrazier/xtenia-devharness.git
```

The whole harness is behind `#ifdef XTENIA_DEV_HARNESS`, so release builds are
unaffected.

## Host side

```bash
pipx inject platformio pyserial PyYAML Pillow   # ffmpeg/imagemagick optional
```

```bash
./host-harness/xtenia_harness.py watch                    # stream device logs
./host-harness/xtenia_harness.py dump-fb --out shot.png   # capture the screen
./host-harness/xtenia_harness.py ls / && ... put/get/rm   # device filesystem
```

## Diagnostics

Each answers one question and exits non-zero when the answer is bad, so they
work in a loop or unattended:

| Tool | Question |
|---|---|
| `reader_soak.py` | does paging through a book actually render, or silently stall? |
| `clock_check.py` | does the device clock get set, and survive a power cycle? |
| `verify_library.py` | does every book on the card appear in the library after a reboot? |
| `sd_reliability.py` | does the SD card enumerate and round-trip data across many cold boots? |
| `verify_web_fileman.py` | does the web file manager work against both volumes? |

They share a habit worth knowing about: **they judge results by what the
device did, not by what it said.** `reader_soak` compares framebuffer CRCs
because the reader can abort a render and leave the previous frame on screen,
which looks like success to anything watching only the log. `clock_check`
matches the firmware's own log lines rather than trusting an HTTP 200, which
only proves a request parsed.

## Tests

Pure logic — log parsing, classification, expectations — is separated from
device I/O so it can be tested without hardware:

```bash
for t in host-harness/test_*.py; do python3 "$t"; done
```

## Licence

MIT. The reader firmwares this drives are independently MIT-licensed works by
their own authors; nothing from them is vendored here.
