# Xtenia dev-harness wire protocol

USB-CDC line-oriented protocol between `xtenia_harness.py` (host) and the
firmware-side library at `tools/firmware-lib/xtenia-devharness/`.

The protocol is asymmetric: host sends ASCII-line commands, firmware emits a
mix of ASCII status lines and binary blocks framed by ASCII headers.

## Encoding

- Default baud: **921600**. Commands work at any baud the host opens.
- Lines are terminated by `\n`. Lines starting with `#` are comments and
  ignored by both sides.
- Binary blocks are introduced by an ASCII header line, followed by exactly
  the declared number of bytes, followed by a terminator line `END\n`.

## Host → device commands

Each command is a single line; whitespace-separated tokens. Unknown commands
are ignored with a warning; the device must never crash on bad input.

| Command                       | Effect                                                |
|-------------------------------|-------------------------------------------------------|
| `ping`                        | reply `PONG <build_sha> <uptime_ms>`                  |
| `info`                        | dump firmware metadata (multi-line, ends `END`)        |
| `press <btn>`                 | inject a button press, `<btn>` ∈ `up,down,back,confirm,left,right,page_back,page_forward,power` |
| `release <btn>`               | inject release; `press` auto-releases after 50 ms unless followed by an explicit `release` within that window |
| `hold <btn> <ms>`             | press then release after `<ms>` ms                    |
| `dump fb`                     | dump current framebuffer once                          |
| `dump auto on`                | begin auto-dump on every `displayBuffer` completion   |
| `dump auto off`               | stop auto-dump                                         |
| `profile sample on <hz>`      | start sampling profiler at `<hz>` (default 1000)      |
| `profile sample off`          | stop sampling, flush remaining buffer                  |
| `profile mark on`             | enable cycle-marker emission for instrumented call sites |
| `profile mark off`            | disable                                                |
| `mark <label>`                | emit a host-injected marker for log alignment          |
| `reset`                       | software reboot via `ESP.restart()` (returns nothing)  |
| `sleep <ms>`                  | go to deep sleep for ms (acknowledged before sleeping) |
| `ls <path>`                   | list directory; emits `L: ls_begin`, one `L: ls_entry name=X size=N type=file\|dir` per entry, then `L: ls_end` (or `E: ls-failed`). See "File paths" below for `lfs:` prefix. |
| `read <path>`                 | stream file contents; emits an `R_FILE:` binary block then `L: read_done` (or `E: read-failed`) |
| `write <path> <size>`         | receive `<size>` bytes and write to `<path>`; device replies `L: write_ready`, host streams payload, device replies `L: write_done` (or `E: write-failed`) |
| `df [path]`                   | emit `L: df fs=<name> total=<bytes> used=<bytes> free=<bytes>` for the filesystem selected by `path` (default `lfs:`), then `L: df_done`. Only LittleFS reports so far; SD would need a FAT walk we haven't wired. |
| `jbig2 <path>`                | decode-probe a JBIG2 file at `<path>` end-to-end (open via `FsMan`, feed through the on-device jbig2dec, discard BMP output to a byte-count sink). Emits `L: jbig2 src_bytes=<N> bmp_bytes=<N> ms=<T> heap_before=<N> heap_after=<N> heap_delta=<D> largest_before=<N> largest_after=<N> ok=<0|1>` then `L: jbig2_done`. "Verifiable reward test" for the decoder — no epub scaffolding needed. |
| `rm <path>`                   | remove a file or recursively remove a directory tree at `<path>`. Emits `L: rm path=<p> type=<file|dir> ok=<0|1>` then `L: rm_done`. Used to wipe stale caches when overwriting a book in place (`/cache/epub_<hash>/`), or clean up test artifacts. |

### File paths

`ls / read / write` accept two path forms:

- **Bare path** (e.g. `/books/foo.epub`) — resolves against the SD card.
  Returns an error if no SD is inserted.
- **`lfs:` prefix** (e.g. `lfs:/cache/spine.bin`) — resolves against the
  internal LittleFS partition. Works whether or not SD is present. Useful
  for pushing the survival-library epubs into flash and for inspecting the
  Epub metadata cache from the host.

## Device → host events

Always one line, prefixed with a 1–2-char tag.

| Tag | Meaning                                                                  |
|-----|--------------------------------------------------------------------------|
| `R:` | refresh: `R: <mode> <ms> <busy_ms> <hash16>` after every `displayBuffer` |
| `B:` | button: `B: <btn> <press|release|long|auto> <ms>`                        |
| `T:` | cycle marker: `T: <label> <enter|exit> <cycles>`                         |
| `P:` | profile sample batch header: `P: samples=<N>` then `<N>` × 4-byte LE PC values, then `END` |
| `H:` | heap snapshot: `H: free=<bytes> largest=<bytes> task=<name> stack_hw=<bytes>` (every 5 s) |
| `M:` | host-injected marker echo: `M: <label> <ms>`                             |
| `L:` | normal log line, passthrough of `LOG_INF/LOG_DBG/LOG_ERR`                |
| `E:` | error: `E: <code> <message>`                                             |
| `!`  | one-shot warning: `! <message>`                                          |

## Frame block

After `dump fb` or whenever auto-dump is on, the device emits:

```
F: w=<W> h=<H> bpp=<B> bytes=<N> mode=<refresh_mode> ts=<ms> hash=<crc32hex>
<N bytes raw, MSB-first 1-bpp on X4: 0=black, 1=white>
END
```

For the X4: `W=800 H=480 B=1 N=48000`. Hash lets the host skip duplicate
frames cheaply.

## File block (`R_FILE:`)

After a `read <path>` command that opens successfully:

```
R_FILE: path=<p> size=<N>
<N bytes raw file contents>
<bare \n terminator>
L: read_done
```

If open fails the device emits `L: read_diag ...` diagnostics followed by
`E: read-failed` and no `R_FILE` block. The trailing bare newline exists so
the host reader thread can re-align to line mode after the binary payload
without needing an `END` sentinel (the file may itself contain `END\n`).

## Profile sample block

```
P: samples=<N> rate_hz=<R> ts=<ms>
<4*N bytes: little-endian uint32 PC values>
END
```

The host symbolicates with `riscv32-esp-elf-addr2line -e firmware.elf -f -C
-i -p` and bins into a flame graph.

## Boot sequence

On reset the firmware emits:

```
# xtenia-devharness <version> on <fork>@<sha>
# build: <pio_env> <YYYY-MM-DDTHH:MM:SSZ>
# protocol: 1
READY
```

The host must wait for `READY` before sending commands. Any line received
before `READY` is treated as boot diagnostics.

## Errors

Any malformed binary block (short read, missing `END`) is recoverable: the
host re-syncs by waiting for the next `READY`-format line or sending `ping`.

The firmware never blocks on host backpressure — if the USB-CDC TX buffer is
full it drops samples and emits `! profile-overflow` once per second of
contiguous overflow.

## Versioning

`protocol: 1` declared at boot. Any breaking change increments the integer.
Host refuses to run scenarios against a mismatched protocol with a clear
error, instructing the user to rebuild the harness library.
