# Integrating XteniaDevHarness into a fork

Three small patches per fork. Each is reversible; the library compiles to
nothing when `XTENIA_DEV_HARNESS` is undefined, so the changes can ship
permanently if the maintainer wants.

We integrate against three forks: **upstream `crosspoint-reader`**,
**`papyrix-reader`**, and **`snapix`**. The same patch shape works for all
three; only the file paths and concrete identifiers (`HalDisplay` vs
`EInkDisplay`, `MappedInputManager::Button` vs the fork-local enum) differ.

## 1. `platformio.ini`

Add the library and a `dev_harness` env. Replace the local `<fork-name>`
when applying.

```ini
lib_deps =
  ${base.lib_deps}
  XteniaDevHarness=symlink:///home/ra/code/xtenia/tools/firmware-lib/xtenia-devharness

[env:dev_harness]
extends = base
build_flags =
  ${base.build_flags}
  -DXTENIA_DEV_HARNESS=1
  -DXTH_FORK_NAME=\"<fork-name>\"
  -DENABLE_SERIAL_LOG
  -DLOG_LEVEL=2
upload_speed = 921600
monitor_speed = 921600
```

The dev env keeps `LOG_LEVEL=2` so existing `LOG_DBG` lines flow as `L:`
events through the harness.

## 2. `src/main.cpp` — initialize and loop

Near the top:

```cpp
#include <XteniaDevHarness.h>
```

In `setup()`, **after** `Serial.begin(921600)` and before any other heavy
initialization:

```cpp
#ifdef XTENIA_DEV_HARNESS
  xtenia::harness().begin(&Serial, /*display=*/nullptr);
  // The display pointer can be wired up after EInkDisplay is constructed.
#endif
```

In `loop()`, **after** `Serial` reads but **before** `MappedInputManager`
update:

```cpp
#ifdef XTENIA_DEV_HARNESS
  xtenia::harness().loop();

  // Splice synthetic events into the input pipeline.
  xtenia::InjectedEvent ev;
  while (xtenia::harness().popInjectedEvent(ev)) {
    // Map ev.btn → MappedInputManager::Button and call the
    // press/release entry point. Each fork has slightly different glue;
    // for crosspoint-reader the entry point is
    //   mappedInput.onSyntheticEvent(button, kind);
    // (helper added in the input shim patch below).
  }
#endif
```

## 3. Input shim — splice synthetic events

Inside `MappedInputManager` (or the fork-equivalent class), add a single
public method:

```cpp
void onSyntheticEvent(Button b, SyntheticKind kind) {
  // Reuse whatever path real button hardware events take. For
  // crosspoint-reader this is the same dispatch as `mappedInput.update()`
  // when a hardware press is detected — wire to `dispatchPress(b)` /
  // `dispatchRelease(b)`.
}
```

Snap the enum mapping in main.cpp; do not bypass `MappedInputManager`'s
debounce/long-press logic — synthetic events should look identical to the
ones real hardware produces, otherwise reader-side debouncing will hide
bugs.

## 4. EInkDisplay — onRefreshComplete

Inside `EInkDisplay::displayBuffer()` (the SDK's, lives in
`open-x4-sdk/libs/display/EInkDisplay/src/EInkDisplay.cpp`), at the very
end of the function — after `waitForRefresh()` returns and BUSY goes low —
add:

```cpp
#ifdef XTENIA_DEV_HARNESS
  uint32_t refresh_ms = millis() - start_ms;       // start_ms taken at fn entry
  uint32_t busy_ms = millis() - busy_start_ms;     // busy_start_ms after MASTER_ACT
  xtenia::harness().onRefreshComplete(
      static_cast<uint8_t>(mode), refresh_ms, busy_ms,
      frameBuffer, bufferSize, displayWidth, displayHeight);
#endif
```

If the fork uses a separate Hal layer (`HalDisplay`), thread the call
through the Hal instead of touching the SDK directly. Either works.

## 5. (optional) Cycle markers in hot paths

In any function we want to study, sprinkle:

```cpp
void renderPage() {
  XTH_SCOPE("renderPage");
  ...
}
```

or paired enter/exit:

```cpp
XTH_MARK_ENTER("layout-pass");
doLayout();
XTH_MARK_EXIT("layout-pass");
```

Macros expand to nothing without the build flag; safe to land on master.

## Per-fork notes

### `crosspoint-reader/` (upstream)

- Existing `MappedInputManager` is at [`src/MappedInputManager.cpp`](../../crosspoint-reader/src/MappedInputManager.cpp). Add the `onSyntheticEvent` shim there.
- `EInkDisplay::displayBuffer` lives in the open-x4-sdk submodule; either
  patch the submodule (and leave the change uncommitted in our local
  worktree) or wrap the call in the fork's `HalDisplay`.
- The CLAUDE.md insists on `tr()` for user-facing strings; harness output
  is non-user-facing, so plain `Serial.printf` in the lib is fine.

### `papyrix-reader/`

- The display class is on a separate driver path — see
  [`papyrix-reader/docs/ssd1677-driver.md`](../../papyrix-reader/docs/ssd1677-driver.md). The hook point is the same (after BUSY-low at end of refresh).
- Papyrix uses LittleFS in addition to SD; `harness.heap` reports apply unchanged.

### `snapix/`

- Already builds with `-O2 + -flto=auto + -DENABLE_SERIAL_LOG`; the dev
  env should inherit those flags so we measure against snapix's actual
  optimized binary, not a re-`-Os`'d one.
- Snapix has IRAM-pinned text rendering; the cycle markers we add must not
  themselves be IRAM-pinned (the harness library uses flash, by design) so
  the marker call out of an IRAM caller is a slow-path that must not be
  in the actual hot loop. Use `XTH_SCOPE` only at the **outer** function
  boundary, not inside per-glyph or per-pixel inner loops.

## Reverting

```bash
cd <fork>
git diff --stat                    # see exactly what changed
git checkout platformio.ini src/main.cpp src/MappedInputManager.cpp \
              open-x4-sdk/libs/display/EInkDisplay/src/EInkDisplay.cpp
```

Or undo just the dev env: leave the lib_deps + library directory in place
(it's harmless without the build flag) and remove the `[env:dev_harness]`
section.
