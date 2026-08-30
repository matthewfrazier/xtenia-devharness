#pragma once

#ifdef XTENIA_DEV_HARNESS

#include <Arduino.h>
#include <stdint.h>

namespace xtenia {

// Buttons the harness can inject. Order matches every fork's
// MappedInputManager::Button so the integration glue's static_cast<int>
// works without a translation table. Do not reorder without updating all
// fork-side glue.
enum class Btn : uint8_t {
  Back = 0, Confirm = 1, Left = 2, Right = 3,
  Up = 4, Down = 5, Power = 6,
  PageBack = 7, PageForward = 8,
  Count
};

// Lifecycle of a single injected event, returned by pop() during the fork's
// input poll.
struct InjectedEvent {
  Btn btn;
  enum class Kind : uint8_t { None, Press, Release, LongPress } kind;
  uint32_t ts_ms;  // monotonic millis() at injection time
};

// PC sample, captured by the high-resolution timer ISR.
struct PCSample {
  uint32_t pc;     // ra/mepc value at sample time
  uint32_t ts_us;  // monotonic micros() at sample time
};

// Fork-supplied callback invoked when `dump fb` arrives. Implementation reads
// the active framebuffer (via fork-specific API like `display.getFrameBuffer`)
// and calls `harness().emitFrame(...)`. Decouples the library from the SDK.
typedef void (*FbDumpCallback)(void* user);

// Fork-supplied callback invoked when `write <path> <size>` arrives. The
// callback is responsible for: (1) creating the parent dir if needed, (2)
// opening `path` on SD/LittleFS for write, (3) reading exactly `size` bytes
// from `tx` and writing them to the file, (4) closing the file. Returns
// true on success. The lib has already acked `L: write_ready` before
// invoking the callback; on return it emits `L: write_done` or `E:
// write-failed`. Decouples the library from the fork-specific FS API.
typedef bool (*FileWriteCallback)(const char* path, uint32_t size, Stream* tx, void* user);

// Fork-supplied callback invoked when `ls <path>` arrives. The callback
// emits one `L: ls_entry name=<n> size=<bytes> type=<file|dir>` line per
// directory entry, then returns true. The lib has already emitted `L:
// ls_begin` before invoking; on return it emits `L: ls_end` (or
// `E: ls-failed`).
typedef bool (*FileListCallback)(const char* path, Stream* tx, void* user);

// Fork-supplied callback invoked when `read <path>` arrives. Reads `path`
// from SD/LittleFS and streams its contents over `tx`. The lib has already
// emitted `R_FILE: size=<bytes>` before invoking and emits `L: read_done`
// after on success (or `E: read-failed`). Decouples lib from FS API.
typedef bool (*FileReadCallback)(const char* path, Stream* tx, void* user);

// Query total/used/free bytes on the filesystem addressed by `path`. Path
// is a router prefix (e.g. "lfs:" or "/") — same convention the other file
// callbacks use. Emit `L: df total=<N> used=<N> free=<N>` on success.
typedef bool (*FileStatCallback)(const char* path, Stream* tx, void* user);

// Decode-probe a JBIG2 file at `path`. Emit `L: jbig2 w=<W> h=<H> ms=<T> bmp_bytes=<N>`
// on success. Used for on-device decoder validation without needing a full
// book/epub — the "verifiable reward test" for the JBIG2 decoder.
typedef bool (*Jbig2ProbeCallback)(const char* path, Stream* tx, void* user);

// Remove a file OR recursively remove a directory tree at `path`. Emit a
// short status line then return true on success. Rare during normal
// operation — mostly used to wipe stale caches when overwriting a book
// in place (the cache dir is keyed by the book's file path hash).
typedef bool (*FileRemoveCallback)(const char* path, Stream* tx, void* user);

class DevHarness {
 public:
  // Initialize. Pass the USB-CDC stream (typically `Serial`). Safe to call
  // once at boot, after Serial.begin().
  void begin(Stream* usb_cdc);

  // Register a fork-supplied callback that knows how to read the current
  // framebuffer and call `emitFrame()`. Optional; if unset, `dump fb`
  // commands are acknowledged but no frame is emitted.
  void setFbDumpCallback(FbDumpCallback cb, void* user = nullptr) {
    fb_cb_ = cb;
    fb_cb_user_ = user;
  }

  // Register a fork-supplied callback that knows how to write a file to
  // SD/LittleFS. Optional; if unset, `write` commands return an error.
  void setFileWriteCallback(FileWriteCallback cb, void* user = nullptr) {
    write_cb_ = cb;
    write_cb_user_ = user;
  }

  // Register a fork-supplied callback that lists a directory.
  void setFileListCallback(FileListCallback cb, void* user = nullptr) {
    list_cb_ = cb;
    list_cb_user_ = user;
  }

  // Register a fork-supplied callback that reads a file's contents.
  void setFileReadCallback(FileReadCallback cb, void* user = nullptr) {
    read_cb_ = cb;
    read_cb_user_ = user;
  }

  // Register a fork-supplied callback for filesystem stats (df).
  void setFileStatCallback(FileStatCallback cb, void* user = nullptr) {
    stat_cb_ = cb;
    stat_cb_user_ = user;
  }

  // Register a fork-supplied callback for JBIG2 decode-probe (jbig2).
  void setJbig2ProbeCallback(Jbig2ProbeCallback cb, void* user = nullptr) {
    jbig2_cb_ = cb;
    jbig2_cb_user_ = user;
  }

  // Register a fork-supplied callback for file/tree removal (rm).
  void setFileRemoveCallback(FileRemoveCallback cb, void* user = nullptr) {
    rm_cb_ = cb;
    rm_cb_user_ = user;
  }

  // Emit a frame block. Called either by the fork's FbDumpCallback or
  // directly after each refresh when auto-dump is enabled and the fork is
  // wired to call onRefreshComplete().
  void emitFrame(const uint8_t* fb, uint32_t fb_size, uint16_t w, uint16_t h,
                 uint8_t mode_hint = 0);

  // Poll. Call once per main loop iteration after Serial reads but before
  // the input manager update. Drains the command parser, emits queued events,
  // flushes profile/frame buffers as needed.
  void loop();

  // Drain a single injected event. Returns false if the queue is empty.
  // Intended to be called from the input layer (a tiny shim above
  // MappedInputManager) to splice synthetic events alongside hardware ones.
  bool popInjectedEvent(InjectedEvent& out);

  // Fork hook: call after each high-level "displayBuffer" wrapper completes.
  // Emits an `R:` refresh event. If auto-dump is on AND the FbDumpCallback
  // is set, the harness will invoke the callback to stream the frame.
  void onRefreshComplete(uint8_t mode, uint32_t refresh_ms, uint32_t busy_ms);

  // Returns true if auto-dump is currently enabled. Forks may use this as a
  // light-touch hook (poll instead of registering a callback): immediately
  // after a displayBuffer call, check this flag and call emitFrame() if set.
  bool autoDump() const { return auto_dump_; }

  // Cycle markers. Use the macros below in fork code; the runtime cost is a
  // single `csrr` + branch when markers are off, or a `csrr` + serial write
  // when on.
  void mark(const char* label, bool entering);

  // Periodic heap report (every ~5 s). Call from loop(); cheap.
  void heapReportIfDue();

  // Set whether the harness is enabled. Disabled = silent no-op except for
  // `ping`/`info`/`reset`. Useful to ship instrumentation in slim builds
  // without paying the runtime cost.
  void setEnabled(bool e) { enabled_ = e; }
  bool isEnabled() const { return enabled_; }

 private:
  void parseLine_(const char* line, size_t len);
  void emitReady_();
  void flushProfileBuffer_();

  Stream* tx_ = nullptr;
  FbDumpCallback fb_cb_ = nullptr;
  void* fb_cb_user_ = nullptr;
  FileWriteCallback write_cb_ = nullptr;
  void* write_cb_user_ = nullptr;
  FileListCallback list_cb_ = nullptr;
  void* list_cb_user_ = nullptr;
  FileReadCallback read_cb_ = nullptr;
  void* read_cb_user_ = nullptr;
  FileStatCallback stat_cb_ = nullptr;
  void* stat_cb_user_ = nullptr;
  Jbig2ProbeCallback jbig2_cb_ = nullptr;
  void* jbig2_cb_user_ = nullptr;
  FileRemoveCallback rm_cb_ = nullptr;
  void* rm_cb_user_ = nullptr;
  bool enabled_ = true;

  // Auto-dump frames after every refresh.
  bool auto_dump_ = false;
  // Sampling profiler state (timer is configured by glue code in src/).
  bool sampling_ = false;
  bool markers_ = true;

  // Tiny ring buffer of injected events.
  static constexpr size_t kEventQDepth = 8;
  InjectedEvent ev_q_[kEventQDepth] = {};
  uint8_t ev_head_ = 0;
  uint8_t ev_tail_ = 0;

  // Line-receive buffer. Long enough for `write <path> <size>` with a
  // generous path; minimal commands fit comfortably.
  char rx_[64] = {};
  uint8_t rx_len_ = 0;

  // Last heap report time.
  uint32_t last_heap_ms_ = 0;

  // Build identity. Defined in src/identity.cpp by build script.
  static const char* kBuildSha;
  static const char* kForkName;
  static const char* kBuildEnv;
};

// Singleton accessor.
DevHarness& harness();

// Cycle-marker macros. Compile to nothing when XTENIA_DEV_HARNESS is unset.
#define XTH_MARK_ENTER(label) ::xtenia::harness().mark(label, true)
#define XTH_MARK_EXIT(label)  ::xtenia::harness().mark(label, false)

// Scoped marker, one per scope. Uses RAII; expands to a stack-allocated
// helper that calls enter/exit.
#define XTH_SCOPE(label)                                          \
  struct _XthGuard_ ## __LINE__ {                                 \
    const char* l;                                                \
    _XthGuard_ ## __LINE__(const char* x) : l(x) {                \
      ::xtenia::harness().mark(l, true);                          \
    }                                                             \
    ~_XthGuard_ ## __LINE__() {                                   \
      ::xtenia::harness().mark(l, false);                         \
    }                                                             \
  } _xth_guard_ ## __LINE__ { label }

}  // namespace xtenia

#else  // !XTENIA_DEV_HARNESS — compile to nothing.

#define XTH_MARK_ENTER(label) ((void)0)
#define XTH_MARK_EXIT(label)  ((void)0)
#define XTH_SCOPE(label)       ((void)0)

#endif  // XTENIA_DEV_HARNESS
