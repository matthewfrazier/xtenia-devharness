# Web harness

Flash, drive and test an Xteink X4 from Chrome, with the device plugged into
the machine running the browser. No toolchain on that machine: the page talks
to the device over Web Serial and flashes with esptool-js (vendored, works
offline).

## Run

    python3 web/serve.py --build papyrix=../papyrix-reader/.pio/build/dev_harness

Open http://localhost:8790 in Chrome or Edge. Web Serial only works from
localhost or https, so to use a server on another machine either:

- serve it over https on the tailnet: `sudo tailscale serve --bg --https=8790 http://127.0.0.1:8790`
- or tunnel it: `ssh -N -L 8790:127.0.0.1:8790 raserver`, then open http://localhost:8790

## What the page does

- Connect: pick the Espressif USB port once; Chrome remembers it.
- Buttons send `press <btn>`; Capture screen sends `dump fb` and draws the frame.
- Update app flashes boot_app0 + firmware.bin (keeps bootloader, partitions and
  data); Flash everything adds bootloader and partition table.
- Automated test runs the same YAML/JSON scenarios as `host-harness/xtenia_harness.py`;
  `capture_frame` PNGs are saved by the server under `--captures`.

## Remote control

`bridge.py` drives whichever tab has the device connected, through the server:

    python3 web/bridge.py status
    python3 web/bridge.py send ping --expect PONG
    python3 web/bridge.py press down
    python3 web/bridge.py frame /tmp/screen.png --rotate 270
    python3 web/bridge.py flash papyrix
    python3 web/bridge.py scenario host-harness/scenarios/page_turn.yaml
    python3 web/bridge.py log --follow

This is how an agent on the build host tests a device plugged into a laptop
elsewhere: the laptop only needs Chrome open on the page.

## Tests

    cd web && npm test && python3 test/test_serve.py
