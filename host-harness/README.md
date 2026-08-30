# Xtenia host harness

Drives the Xteink X4 over USB-CDC for profiling, screen capture, and
synthetic UI input. Pairs with the firmware-side library at
`tools/firmware-lib/xtenia-devharness/`.

## Install

```bash
pipx inject platformio pyserial PyYAML Pillow
# optional, for profile symbolication and video assembly:
sudo apt install ffmpeg imagemagick
```

The PIO toolchain already includes `riscv32-esp-elf-addr2line`. The host
harness finds it automatically.

## Build a dev-harness firmware

The harness only works against a firmware that includes the
`XteniaDevHarness` library. Each fork needs three small integration points
applied (see `tools/patches/INTEGRATION.md`):

1. Add the library to `lib_deps`
2. Add a `dev` PIO env that defines `-DXTENIA_DEV_HARNESS=1`
3. Wire `harness().begin()`, `harness().loop()`, the input shim, and the
   `onRefreshComplete()` hook in the fork's `main.cpp` and display driver

Then:
```bash
cd /home/ra/code/xtenia/<fork>
pio run -e dev_harness -t upload
```

## Quick reference

```bash
# stream device logs
./xtenia_harness.py watch

# capture a single framebuffer
./xtenia_harness.py dump-fb --out measurements/frames/now.png

# run a scenario
./xtenia_harness.py scenario scenarios/page_turn.yaml

# 10-second sampling profile, symbolicated
./xtenia_harness.py profile --duration 10 \
    --elf ../crosspoint-reader/.pio/build/dev_harness/firmware.elf \
    --out measurements/profiles/baseline.svg

# stitch captured frames into mp4
./xtenia_harness.py make-video --frames measurements/frames \
    --out measurements/videos/page-turns.mp4 --fps 2
```

## Output layout

```
measurements/
├── frames/           PNG / PBM screenshots (input to make-video)
├── profiles/         symbolicated samples + SVG flamegraphs
├── logs/             raw serial capture (rolled per session)
└── corpus/           EPUBs + PDFs the device scenarios reference

.videos/              git-ignored. Reviewed via xdg-open / mpv / vlc.
├── raw/              <fork>__<scenario>__<profile>__<ts>[__<tag>].mp4
└── compare/          montages built via `xtenia_harness.py compare`
```

Paths are anchored at the workspace root regardless of the cwd you invoked
the harness from. See `.videos/README.md` for naming conventions and the
real-time vs fixed-fps trade-off.

## Comparison

```bash
# three-fork hstack at the same scenario+profile
./xtenia_harness.py compare --layout hstack --slug page-turn-three-fork \
    --inputs 'snapix__page_turn__balanced__*.mp4' \
             'papyrix-reader__page_turn__balanced__*.mp4' \
             'crosspoint-reader__page_turn__balanced__*.mp4'

# 2x2 grid of profile presets on the same fork
./xtenia_harness.py compare --layout grid --slug snapix-profile-grid \
    --inputs 'snapix__page_turn__stock__*.mp4' \
             'snapix__page_turn__balanced__*.mp4' \
             'snapix__page_turn__responsive__*.mp4' \
             'snapix__page_turn__quality__*.mp4'
```

Each input slot accepts either an explicit file path or a glob; for globs,
the **newest** match in `.videos/raw/` wins. Each cell gets an on-screen
label derived from the filename.

## Protocol

See `../PROTOCOL.md` for the full wire spec. Briefly: line-oriented ASCII
commands from host; ASCII status lines + binary blocks from device, framed
with `END\n`. Native USB-CDC at 921600 baud transfers 48 KB framebuffers in
~500 ms.

## Troubleshooting

- **no `/dev/ttyACM*`** — ESP32-C3 native USB only enumerates after the
  firmware initializes USB-CDC (~50 ms after reset). If you see only
  `/dev/ttyUSB*`, that's a different serial-bridge device. Check `lsusb`
  for vendor `303a`.
- **permission denied opening port** — add yourself to `dialout`:
  `sudo usermod -aG dialout $USER` and re-login.
- **`device not READY`** — the firmware boots but never emits the `READY`
  banner. Likely the harness lib isn't initialized; re-check the
  integration patch's `harness().begin()` call site.
- **frames decode as garbage** — the host expects 1-bpp MSB-first with
  `0=black, 1=white` (the SSD1677 native order). PBM is `1=black`, so we
  invert; if your fork's framebuffer is pre-inverted (rare), tweak
  `pbm_from_fb()` in `xtenia_harness.py`.
