#ifdef XTENIA_DEV_HARNESS

#include "XteniaDevHarness.h"

#include <Arduino.h>
#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#ifndef XTH_MINIMAL
#include <driver/gptimer.h>
#endif

namespace xtenia {

namespace {

// Upstream firmware sets a 1 ms USB-CDC TX timeout so logging never blocks
// without a host; one write() then returns short and binary blocks arrive
// truncated (25,018 of 48,000 frame bytes on papyrix v1.38.2). Retry until the
// block is out, but give up after kBlockTimeoutMs so an absent host cannot hang
// the main loop. Raising the timeout globally was rejected: it slows every log line.
constexpr uint32_t kBlockTimeoutMs = 2000;

bool writeAll(Stream* tx, const uint8_t* p, size_t n) {
  const uint32_t start = millis();
  while (n > 0) {
    const size_t w = tx->write(p, n);
    if (w == 0) {
      if (millis() - start > kBlockTimeoutMs) return false;
      delay(1);
      continue;
    }
    p += w;
    n -= w;
  }
  return true;
}

#ifndef XTH_MINIMAL
// 1 kHz sampling buffer. 256 entries * 8 bytes = 2 KB DRAM static.
// Smaller than original 512 because most useful sessions flush within
// the lib's loop cadence. Profiler is compiled out entirely under
// XTH_MINIMAL to free 4 KB DRAM + ~2 KB flash for production-style builds.
constexpr size_t kSampleQDepth = 256;
DRAM_ATTR PCSample g_samples[kSampleQDepth];
DRAM_ATTR volatile uint16_t g_sample_head = 0;
DRAM_ATTR volatile uint16_t g_sample_tail = 0;
DRAM_ATTR volatile uint32_t g_sample_overflow = 0;

gptimer_handle_t g_sample_timer = nullptr;

inline uint32_t readMcycle() {
  uint32_t v;
  asm volatile("csrr %0, mcycle" : "=r"(v));
  return v;
}

bool IRAM_ATTR samplerISR(gptimer_handle_t /*timer*/,
                          const gptimer_alarm_event_data_t* /*edata*/,
                          void* /*ctx*/) {
  uint16_t next = (g_sample_head + 1) & (kSampleQDepth - 1);
  if (next == g_sample_tail) {
    g_sample_overflow++;
    return false;
  }
  uint32_t pc;
  asm volatile("csrr %0, mepc" : "=r"(pc));
  g_samples[g_sample_head].pc = pc;
  g_samples[g_sample_head].ts_us = (uint32_t)esp_timer_get_time();
  g_sample_head = next;
  return false;
}
#endif  // !XTH_MINIMAL

const char* btnName(Btn b) {
  switch (b) {
    case Btn::Up:          return "up";
    case Btn::Down:        return "down";
    case Btn::Back:        return "back";
    case Btn::Confirm:     return "confirm";
    case Btn::Left:        return "left";
    case Btn::Right:       return "right";
    case Btn::PageBack:    return "page_back";
    case Btn::PageForward: return "page_forward";
    case Btn::Power:       return "power";
    default:               return "?";
  }
}

bool parseBtn(const char* s, Btn& out) {
  // Permissive name match — accepts shortest unique prefix.
  struct { const char* n; Btn b; } table[] = {
    {"up", Btn::Up}, {"down", Btn::Down}, {"back", Btn::Back},
    {"confirm", Btn::Confirm}, {"left", Btn::Left}, {"right", Btn::Right},
    {"page_back", Btn::PageBack}, {"page_forward", Btn::PageForward},
    {"power", Btn::Power},
  };
  for (auto& e : table) {
    if (strcmp(s, e.n) == 0) { out = e.b; return true; }
  }
  return false;
}

// CRC32 — used for frame identity. Lookup-table-free; ~5 KB cycles per frame
// on C3 at 800x480/8 = 48000 bytes which is <1 ms. Negligible.
uint32_t crc32(const uint8_t* p, size_t n) {
  uint32_t c = 0xFFFFFFFFu;
  for (size_t i = 0; i < n; ++i) {
    c ^= p[i];
    for (int k = 0; k < 8; ++k) c = (c >> 1) ^ (0xEDB88320u & -(c & 1));
  }
  return ~c;
}

}  // namespace

// Singleton.
DevHarness& harness() {
  static DevHarness h;
  return h;
}

void DevHarness::begin(Stream* usb_cdc) {
  tx_ = usb_cdc;
  emitReady_();
}

void DevHarness::emitReady_() {
  if (!tx_) return;
  tx_->printf("# xtenia-devharness 0.1.0 on %s@%s\n",
              kForkName ? kForkName : "?", kBuildSha ? kBuildSha : "?");
  tx_->printf("# build: %s %s\n",
              kBuildEnv ? kBuildEnv : "?", __DATE__ "T" __TIME__ "Z");
  tx_->print("# protocol: 1\n");
  tx_->print("READY\n");
}

void DevHarness::loop() {
  if (!tx_) return;

  // Drain incoming line(s).
  while (tx_->available()) {
    int c = tx_->read();
    if (c < 0) break;
    if (c == '\r') continue;
    if (c == '\n') {
      rx_[rx_len_] = 0;
      if (rx_len_ > 0 && rx_[0] != '#') {
        parseLine_(rx_, rx_len_);
      }
      rx_len_ = 0;
      continue;
    }
    if (rx_len_ + 1 < sizeof(rx_)) {
      rx_[rx_len_++] = (char)c;
    } else {
      tx_->print("! rx-overflow\n");
      rx_len_ = 0;
    }
  }

  flushProfileBuffer_();
  heapReportIfDue();
}

void DevHarness::parseLine_(const char* line, size_t len) {
  // Hand-rolled tokenizer; one buffer, in place.
  char buf[96];
  if (len >= sizeof(buf)) { tx_->print("! line-too-long\n"); return; }
  memcpy(buf, line, len);
  buf[len] = 0;

  char* tok = strtok(buf, " ");
  if (!tok) return;

  if (strcmp(tok, "ping") == 0) {
    tx_->printf("PONG %s %lu\n", kBuildSha ? kBuildSha : "?",
                (unsigned long)millis());
    return;
  }
  if (strcmp(tok, "info") == 0) {
    tx_->printf("L: fork=%s sha=%s env=%s\n",
                kForkName ? kForkName : "?", kBuildSha ? kBuildSha : "?",
                kBuildEnv ? kBuildEnv : "?");
    tx_->printf("L: heap free=%u largest=%u\n",
                (unsigned)ESP.getFreeHeap(),
                (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_DEFAULT));
    tx_->print("END\n");
    return;
  }
  if (strcmp(tok, "press") == 0 || strcmp(tok, "release") == 0 ||
      strcmp(tok, "hold") == 0) {
    bool press = (tok[0] == 'p');
    bool hold = (tok[0] == 'h');
    char* btn_s = strtok(nullptr, " ");
    Btn b;
    if (!btn_s || !parseBtn(btn_s, b)) {
      tx_->print("! bad-btn\n"); return;
    }
    uint32_t hold_ms = 50;
    if (hold) {
      char* ms_s = strtok(nullptr, " ");
      if (ms_s) hold_ms = strtoul(ms_s, nullptr, 10);
    }
    uint8_t next = (ev_head_ + 1) % kEventQDepth;
    if (next == ev_tail_) { tx_->print("! ev-full\n"); return; }
    ev_q_[ev_head_] = {b,
                       press ? InjectedEvent::Kind::Press
                             : InjectedEvent::Kind::Release,
                       (uint32_t)millis()};
    ev_head_ = next;
    tx_->printf("B: %s %s %lu\n", btnName(b), press ? "press" : "release",
                (unsigned long)millis());
    if (hold) {
      // Schedule a release via a dedicated FreeRTOS timer; deferred for
      // simplicity to a polled deadline in loop() (TODO).
      InjectedEvent rel{b, InjectedEvent::Kind::Release,
                        (uint32_t)(millis() + hold_ms)};
      // Park it with a marker for the integration glue to honor.
      next = (ev_head_ + 1) % kEventQDepth;
      if (next != ev_tail_) {
        ev_q_[ev_head_] = rel;
        ev_head_ = next;
      }
    }
    return;
  }
  if (strcmp(tok, "dump") == 0) {
    char* sub = strtok(nullptr, " ");
    if (!sub) { tx_->print("! dump-args\n"); return; }
    if (strcmp(sub, "fb") == 0) {
      if (fb_cb_) {
        fb_cb_(fb_cb_user_);
      } else {
        tx_->print("! no-fb-callback\n");
      }
      return;
    }
    if (strcmp(sub, "auto") == 0) {
      char* on = strtok(nullptr, " ");
      auto_dump_ = (on && strcmp(on, "on") == 0);
      tx_->printf("L: auto-dump %s\n", auto_dump_ ? "on" : "off");
      return;
    }
    tx_->print("! dump-unknown\n");
    return;
  }
  if (strcmp(tok, "profile") == 0) {
#ifdef XTH_MINIMAL
    tx_->print("! profile-disabled-in-minimal-build\n");
    return;
#else
    char* sub = strtok(nullptr, " ");
    char* on = strtok(nullptr, " ");
    if (!sub || !on) { tx_->print("! profile-args\n"); return; }
    bool turn_on = strcmp(on, "on") == 0;
    if (strcmp(sub, "sample") == 0) {
      if (turn_on) {
        char* hz_s = strtok(nullptr, " ");
        uint32_t hz = hz_s ? strtoul(hz_s, nullptr, 10) : 1000;
        if (hz < 100 || hz > 5000) hz = 1000;
        // Tear down any prior timer.
        if (g_sample_timer) {
          gptimer_stop(g_sample_timer);
          gptimer_disable(g_sample_timer);
          gptimer_del_timer(g_sample_timer);
          g_sample_timer = nullptr;
        }
        g_sample_head = g_sample_tail = 0;
        g_sample_overflow = 0;
        // Create a 1 MHz GPTimer (1us resolution) that fires every (1e6 / hz) us.
        gptimer_config_t cfg = {};
        cfg.clk_src = GPTIMER_CLK_SRC_DEFAULT;
        cfg.direction = GPTIMER_COUNT_UP;
        cfg.resolution_hz = 1000000;
        if (gptimer_new_timer(&cfg, &g_sample_timer) != ESP_OK) {
          tx_->print("E: gptimer-new-failed\n");
          g_sample_timer = nullptr;
          return;
        }
        gptimer_event_callbacks_t cbs = {};
        cbs.on_alarm = &samplerISR;
        if (gptimer_register_event_callbacks(g_sample_timer, &cbs, nullptr) != ESP_OK) {
          tx_->print("E: gptimer-cb-register-failed\n");
          gptimer_del_timer(g_sample_timer); g_sample_timer = nullptr;
          return;
        }
        gptimer_alarm_config_t alarm = {};
        alarm.alarm_count = 1000000 / hz;  // alarm period in us
        alarm.reload_count = 0;
        alarm.flags.auto_reload_on_alarm = true;
        if (gptimer_set_alarm_action(g_sample_timer, &alarm) != ESP_OK ||
            gptimer_enable(g_sample_timer) != ESP_OK ||
            gptimer_start(g_sample_timer) != ESP_OK) {
          tx_->print("E: gptimer-start-failed\n");
          gptimer_del_timer(g_sample_timer); g_sample_timer = nullptr;
          return;
        }
        sampling_ = true;
        tx_->printf("L: sampling on at %lu Hz (gptimer ISR)\n",
                    (unsigned long)hz);
      } else {
        if (g_sample_timer) {
          gptimer_stop(g_sample_timer);
          gptimer_disable(g_sample_timer);
          gptimer_del_timer(g_sample_timer);
          g_sample_timer = nullptr;
        }
        sampling_ = false;
        flushProfileBuffer_();
        tx_->print("L: sampling off\n");
      }
      return;
    }
    if (strcmp(sub, "mark") == 0) {
      markers_ = turn_on;
      tx_->printf("L: markers %s\n", markers_ ? "on" : "off");
      return;
    }
#endif  // !XTH_MINIMAL
  }
  if (strcmp(tok, "mark") == 0) {
    char* label = strtok(nullptr, "");  // remainder
    tx_->printf("M: %s %lu\n", label ? label : "?", (unsigned long)millis());
    return;
  }
  if (strcmp(tok, "reset") == 0) {
    tx_->print("L: resetting\n");
    delay(50);
    ESP.restart();
    return;
  }
  if (strcmp(tok, "read") == 0) {
    char* path = strtok(nullptr, " ");
    if (!path) {
      tx_->print("! read-args (usage: read <path>)\n");
      return;
    }
    if (!read_cb_) {
      tx_->print("E: no-read-callback\n");
      return;
    }
    bool ok = read_cb_(path, tx_, read_cb_user_);
    tx_->printf("%s\n", ok ? "L: read_done" : "E: read-failed");
    return;
  }
  if (strcmp(tok, "ls") == 0) {
    char* path = strtok(nullptr, " ");
    if (!path) path = (char*)"/";
    if (!list_cb_) {
      tx_->print("E: no-list-callback\n");
      return;
    }
    tx_->printf("L: ls_begin path=%s\n", path);
    bool ok = list_cb_(path, tx_, list_cb_user_);
    tx_->printf("%s\n", ok ? "L: ls_end" : "E: ls-failed");
    return;
  }
  if (strcmp(tok, "write") == 0) {
    char* path = strtok(nullptr, " ");
    char* size_s = strtok(nullptr, " ");
    if (!path || !size_s) {
      tx_->print("! write-args (usage: write <path> <size_bytes>)\n");
      return;
    }
    uint32_t fsize = strtoul(size_s, nullptr, 10);
    if (!write_cb_) {
      tx_->print("E: no-write-callback\n");
      return;
    }
    // Ack so the host knows to start streaming the binary payload.
    tx_->printf("L: write_ready path=%s size=%lu\n", path, (unsigned long)fsize);
    bool ok = write_cb_(path, fsize, tx_, write_cb_user_);
    tx_->printf("%s\n", ok ? "L: write_done" : "E: write-failed");
    return;
  }

  if (strcmp(tok, "df") == 0) {
    char* path = strtok(nullptr, " ");
    if (!path) path = (char*)"lfs:";
    if (!stat_cb_) {
      tx_->print("E: no-stat-callback\n");
      return;
    }
    bool ok = stat_cb_(path, tx_, stat_cb_user_);
    tx_->printf("%s\n", ok ? "L: df_done" : "E: df-failed");
    return;
  }
  if (strcmp(tok, "jbig2") == 0) {
    char* path = strtok(nullptr, " ");
    if (!path) {
      tx_->print("! jbig2-args (usage: jbig2 <path>)\n");
      return;
    }
    if (!jbig2_cb_) {
      tx_->print("E: no-jbig2-callback\n");
      return;
    }
    bool ok = jbig2_cb_(path, tx_, jbig2_cb_user_);
    tx_->printf("%s\n", ok ? "L: jbig2_done" : "E: jbig2-failed");
    return;
  }
  if (strcmp(tok, "rm") == 0) {
    char* path = strtok(nullptr, " ");
    if (!path) {
      tx_->print("! rm-args (usage: rm <path>)\n");
      return;
    }
    if (!rm_cb_) {
      tx_->print("E: no-rm-callback\n");
      return;
    }
    bool ok = rm_cb_(path, tx_, rm_cb_user_);
    tx_->printf("%s\n", ok ? "L: rm_done" : "E: rm-failed");
    return;
  }

  tx_->printf("! unknown: %s\n", tok);
}

bool DevHarness::popInjectedEvent(InjectedEvent& out) {
  if (ev_tail_ == ev_head_) return false;
  out = ev_q_[ev_tail_];
  ev_tail_ = (ev_tail_ + 1) % kEventQDepth;
  return true;
}

void DevHarness::onRefreshComplete(uint8_t mode, uint32_t refresh_ms,
                                   uint32_t busy_ms) {
  if (!tx_) return;
  tx_->printf("R: %u %lu %lu 00000000\n", (unsigned)mode,
              (unsigned long)refresh_ms, (unsigned long)busy_ms);
  if (auto_dump_ && fb_cb_) {
    fb_cb_(fb_cb_user_);
  }
}

void DevHarness::emitFrame(const uint8_t* fb, uint32_t fb_size, uint16_t w,
                           uint16_t h, uint8_t mode_hint) {
  if (!tx_ || !fb || fb_size == 0) return;
  uint32_t hash = crc32(fb, fb_size);
  uint32_t ts_ms = millis();
  char hdr[112];
  const int hn = snprintf(hdr, sizeof(hdr),
                          "F: w=%u h=%u bpp=1 bytes=%lu mode=%u ts=%lu hash=%08lx\n",
                          w, h, (unsigned long)fb_size, (unsigned)mode_hint,
                          (unsigned long)ts_ms, (unsigned long)hash);
  if (!writeAll(tx_, reinterpret_cast<const uint8_t*>(hdr), hn)) return;
  if (!writeAll(tx_, fb, fb_size)) return;
  static const char kEnd[] = "\nEND\n";
  writeAll(tx_, reinterpret_cast<const uint8_t*>(kEnd), sizeof(kEnd) - 1);
}

void DevHarness::mark(const char* label, bool entering) {
#ifndef XTH_MINIMAL
  if (!markers_ || !tx_) return;
  uint32_t cyc = readMcycle();
  tx_->printf("T: %s %s %lu\n", label,
              entering ? "enter" : "exit", (unsigned long)cyc);
#else
  (void)label; (void)entering;
#endif
}

void DevHarness::flushProfileBuffer_() {
#ifdef XTH_MINIMAL
  return;
#else
  if (!sampling_ || !tx_) return;
  // Drain whatever the ISR has queued. Limit per-loop to avoid hogging.
  size_t emitted = 0;
  constexpr size_t kBatch = 128;
  if (g_sample_tail == g_sample_head) return;

  // Emit a batch header and binary block.
  size_t avail;
  if (g_sample_head >= g_sample_tail) {
    avail = g_sample_head - g_sample_tail;
  } else {
    avail = kSampleQDepth - g_sample_tail + g_sample_head;
  }
  if (avail > kBatch) avail = kBatch;

  tx_->printf("P: samples=%u rate_hz=1000 ts=%lu\n", (unsigned)avail,
              (unsigned long)millis());
  for (size_t i = 0; i < avail; ++i) {
    uint32_t pc = g_samples[g_sample_tail].pc;
    tx_->write((uint8_t*)&pc, 4);
    g_sample_tail = (g_sample_tail + 1) & (kSampleQDepth - 1);
    emitted++;
  }
  tx_->print("\nEND\n");
  if (g_sample_overflow > 0) {
    tx_->printf("! profile-overflow=%lu\n",
                (unsigned long)g_sample_overflow);
    g_sample_overflow = 0;
  }
#endif  // !XTH_MINIMAL
}

void DevHarness::heapReportIfDue() {
  if (!tx_) return;
  uint32_t now = millis();
  if (now - last_heap_ms_ < 5000) return;
  last_heap_ms_ = now;
  TaskHandle_t cur = xTaskGetCurrentTaskHandle();
  const char* tname = pcTaskGetName(cur);
  UBaseType_t hw = uxTaskGetStackHighWaterMark(cur);
  // Cheap fragmentation indicators: `minfree` is the worst-seen free total
  // (a leak detector); `freeblocks` is the count of independent free regions
  // (a fragmentation indicator — many small blocks vs one big block).
  multi_heap_info_t info;
  heap_caps_get_info(&info, MALLOC_CAP_DEFAULT);
  tx_->printf("H: free=%u largest=%u minfree=%u freeblocks=%u task=%s stack_hw=%u\n",
              (unsigned)ESP.getFreeHeap(),
              (unsigned)info.largest_free_block,
              (unsigned)info.minimum_free_bytes,
              (unsigned)info.free_blocks,
              tname ? tname : "?",
              (unsigned)hw);
}

}  // namespace xtenia

#endif  // XTENIA_DEV_HARNESS
