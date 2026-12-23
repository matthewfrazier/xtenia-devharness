import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { HarnessParser, frameToRgba } from "../static/protocol.js";
import { parseScenario, runScenario } from "../static/scenario.js";

const enc = (s) => new TextEncoder().encode(s);
const cat = (...parts) => {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let o = 0;
  for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
};

function collect(chunks, chunkSize) {
  const events = [];
  const p = new HarnessParser((e) => events.push(e));
  const all = cat(...chunks);
  for (let i = 0; i < all.length; i += chunkSize) p.feed(all.subarray(i, i + chunkSize));
  return events;
}

test("frame block containing newline and END bytes decodes intact across any chunking", () => {
  const fb = new Uint8Array(48000).map((_, i) => i * 7);
  fb.set(enc("\nEND\n"), 100);
  const stream = [enc("L: before\nF: w=800 h=480 bpp=1 bytes=48000 mode=0 ts=5 hash=abc\n"), fb, enc("\nEND\nPONG sha 12\n")];
  for (const size of [1, 7, 64, 4096, 100000]) {
    const ev = collect(stream, size);
    assert.deepEqual(ev.map((e) => e.type), ["line", "frame", "line"], `chunk ${size}`);
    assert.equal(ev[1].fields.w, "800");
    assert.deepEqual(ev[1].data, fb);
    assert.equal(ev[2].text, "PONG sha 12");
  }
});

test("file block ends at bare newline; following log line survives", () => {
  const ev = collect([enc("R_FILE: path=/a.txt size=3\nEND\nL: read_done\n")], 5);
  assert.equal(ev[0].type, "file");
  assert.equal(new TextDecoder().decode(ev[0].data), "END");
  assert.equal(ev[1].text, "L: read_done");
});

test("profile block is samples*4 bytes", () => {
  const ev = collect([enc("P: samples=2 rate_hz=1000 ts=1\n"), new Uint8Array(8).fill(1), enc("END\n")], 3);
  assert.equal(ev[0].type, "profile");
  assert.equal(ev[0].data.length, 8);
  assert.equal(ev.length, 1);
});

test("zero-length frame emits and resyncs", () => {
  const ev = collect([enc("F: w=0 h=0 bpp=1 bytes=0\n\nEND\nok\n")], 2);
  assert.deepEqual(ev.map((e) => e.type), ["frame", "line"]);
});

test("frameToRgba maps bit 0 to black, MSB first, and rotates", () => {
  const data = Uint8Array.from([0b01111111, 0xff]); // 16x1, pixel 0 black
  const r0 = frameToRgba(data, 16, 1, 0);
  assert.equal(r0.pixels[0], 0);
  assert.equal(r0.pixels[4], 255);
  const r90 = frameToRgba(data, 16, 1, 90);
  assert.equal(r90.width, 1);
  assert.equal(r90.height, 16);
  assert.equal(r90.pixels[0], 0);
});

test("existing YAML scenarios parse into the steps the Python harness runs", () => {
  const steps = parseScenario(readFileSync(new URL("../../host-harness/scenarios/menu_jumppage_test.yaml", import.meta.url), "utf8"));
  assert.deepEqual(steps.slice(0, 5), [
    { dump_auto: "on" },
    { mark: "start" },
    { sleep_ms: 1500 },
    { dump_fb: "" },
    { capture_frame: "measurements/frames/jp-01-baseline.png" },
  ]);
  assert.deepEqual(parseScenario("- hold: { btn: confirm, ms: 800 }\n- ping"), [{ hold: { btn: "confirm", ms: 800 } }, "ping"]);
  for (const f of ["page_turn.yaml", "menu_jumppage_test.yaml"]) {
    parseScenario(readFileSync(new URL(`../../host-harness/scenarios/${f}`, import.meta.url), "utf8"));
  }
});

test("runScenario sends commands and saves captured frames by template", async () => {
  const sent = [], saved = [];
  let frames = 0;
  const dev = {
    send: async (l) => { sent.push(l); },
    counts: () => ({ frame: frames, refresh: 0 }),
    waitFor: async (_type, n) => { frames = Math.max(frames, n); return {}; },
    saveFrame: async (name) => saved.push(name),
  };
  await runScenario(parseScenario('- press: down\n- dump_fb: ""\n- capture_frame: out=f/page-{i:03d}.png\n- ping'), dev);
  assert.deepEqual(sent, ["press down", "dump fb", "ping"]);
  assert.deepEqual(saved, ["f/page-000.png"]);
});
