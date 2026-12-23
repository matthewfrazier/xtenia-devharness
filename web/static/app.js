import { HarnessParser, frameToRgba } from "./protocol.js";
import { parseScenario, runScenario } from "./scenario.js";
import { ESPLoader, Transport } from "./vendor/esptool-js/bundle.js";

// Relative API paths only work from a directory URL (the page may be mounted under a prefix).
if (!location.pathname.endsWith("/") && !location.pathname.endsWith(".html")) {
  location.replace(location.pathname + "/" + location.search);
}

const $ = (id) => document.getElementById(id);
const ESPRESSIF_VID = 0x303a;
const BAUD = 921600;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const enc = new TextEncoder();

// ---------------------------------------------------------------- log

const logEl = $("log");
const logLines = [];
const outbox = [];

function log(text) {
  outbox.push(text);
  logLines.push(text);
  if (logLines.length > 3000) logLines.splice(0, logLines.length - 3000);
  if ($("hide-heap").checked && text.startsWith("H:")) return;
  const atBottom = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 20;
  logEl.append(text + "\n");
  if (logEl.childNodes.length > 3000) logEl.firstChild.remove();
  if (atBottom) logEl.scrollTop = logEl.scrollHeight;
}

function redrawLog() {
  const hide = $("hide-heap").checked;
  logEl.textContent = logLines.filter((l) => !(hide && l.startsWith("H:"))).join("\n") + "\n";
  logEl.scrollTop = logEl.scrollHeight;
}

setInterval(() => {
  if (!outbox.length) return;
  const lines = outbox.splice(0);
  fetch("api/log", { method: "POST", body: JSON.stringify({ lines }) }).catch(() => {});
}, 1000);

// ---------------------------------------------------------------- device

class Device {
  constructor() {
    this.port = null;
    this.reader = null;
    this.closing = false;
    this.counts = { line: 0, frame: 0, refresh: 0 };
    this.lastFrame = null;
    this.listeners = new Set();
    this.parser = new HarnessParser((e) => this.onEvent(e));
  }

  get isOpen() { return !!this.port?.writable; }

  async open(port) {
    this.port = port;
    this.closing = false;
    await port.open({ baudRate: BAUD, bufferSize: 65536 });
    this.parser = new HarnessParser((e) => this.onEvent(e));
    this.reading = this.readLoop();
    setConnected(true);
  }

  async readLoop() {
    while (this.port?.readable && !this.closing) {
      this.reader = this.port.readable.getReader();
      try {
        for (;;) {
          const { value, done } = await this.reader.read();
          if (done) break;
          this.parser.feed(value);
        }
      } catch (e) {
        if (!this.closing) log(`! serial read stopped: ${e.message}`);
      } finally {
        this.reader.releaseLock();
      }
    }
    if (!this.closing) setConnected(false);
  }

  async close() {
    this.closing = true;
    try { await this.reader?.cancel(); } catch { /* already gone */ }
    await this.reading;
    try { await this.port?.close(); } catch { /* already closed */ }
    setConnected(false);
  }

  async send(line) {
    if (!this.isOpen) throw new Error("device not connected");
    const w = this.port.writable.getWriter();
    try { await w.write(enc.encode(line + "\n")); } finally { w.releaseLock(); }
  }

  onEvent(e) {
    if (e.type === "line") {
      this.counts.line++;
      if (e.text.startsWith("R: ")) this.counts.refresh++;
      log(e.text);
    } else if (e.type === "frame") {
      this.counts.frame++;
      this.lastFrame = e;
      showFrame(e);
      log(e.header);
    } else {
      log(`${e.header}  (${e.data.length} bytes)`);
    }
    for (const fn of this.listeners) fn(e);
  }

  waitFor(type, count, timeoutMs) {
    return new Promise((resolve, reject) => {
      const done = () => this.counts[type] >= count;
      if (done()) return resolve(this.lastFrame);
      const t = setTimeout(() => { this.listeners.delete(fn); reject(new Error(`timed out waiting for ${type}`)); }, timeoutMs);
      const fn = () => { if (done()) { clearTimeout(t); this.listeners.delete(fn); resolve(this.lastFrame); } };
      this.listeners.add(fn);
    });
  }

  // Send a line and collect the lines that follow, until one matches `expect` or waitMs passes.
  async sendExpect(line, expect, waitMs = 2000) {
    const lines = [];
    const re = expect ? new RegExp(expect) : null;
    let matched = false;
    let wake;
    const fn = (e) => {
      if (e.type !== "line" || e.text.startsWith("H:")) return;
      lines.push(e.text);
      if (re && re.test(e.text)) { matched = true; wake?.(); }
    };
    this.listeners.add(fn);
    try {
      await this.send(line);
      await Promise.race([sleep(waitMs), new Promise((r) => { wake = r; })]);
    } finally {
      this.listeners.delete(fn);
    }
    return { lines, matched };
  }
}

const dev = new Device();

async function openFirstKnownPort(timeoutMs = 0) {
  const deadline = Date.now() + timeoutMs;
  do {
    const ports = (await navigator.serial.getPorts()).filter((p) => p.getInfo().usbVendorId === ESPRESSIF_VID);
    for (const p of ports) {
      try { await dev.open(p); return true; } catch { /* still enumerating */ }
    }
    if (timeoutMs) await sleep(500);
  } while (Date.now() < deadline);
  return false;
}

// ---------------------------------------------------------------- screen

function renderFrame(frame, rotate) {
  const w = Number(frame.fields.w), h = Number(frame.fields.h);
  const img = frameToRgba(frame.data, w, h, rotate);
  const canvas = document.createElement("canvas");
  canvas.width = img.width;
  canvas.height = img.height;
  canvas.getContext("2d").putImageData(new ImageData(img.pixels, img.width, img.height), 0, 0);
  return canvas;
}

function showFrame(frame) {
  const src = renderFrame(frame, Number($("rotate").value));
  const c = $("screen");
  c.width = src.width;
  c.height = src.height;
  c.getContext("2d").drawImage(src, 0, 0);
  $("frame-meta").textContent = frame.header;
  const a = $("save-png");
  a.href = c.toDataURL("image/png");
  a.hidden = false;
}

const pngBlob = (canvas) => new Promise((r) => canvas.toBlob(r, "image/png"));

async function saveCapture(name, frame, rotate) {
  const blob = await pngBlob(renderFrame(frame, rotate ?? Number($("rotate").value)));
  const r = await fetch(`api/captures?name=${encodeURIComponent(name)}`, { method: "POST", body: blob });
  if (!r.ok) throw new Error(`saving ${name} failed: ${r.status}`);
  log(`# saved ${name}`);
}

async function captureFrame() {
  const since = dev.counts.frame;
  await dev.send("dump fb");
  return dev.waitFor("frame", since + 1, 10000);
}

// ---------------------------------------------------------------- flash

let builds = [];

async function loadBuilds() {
  try {
    builds = await (await fetch("api/builds")).json();
  } catch {
    builds = [];
  }
  const sel = $("build");
  sel.replaceChildren(...builds.map((b) => new Option(`${b.name}  ${b.describe || ""}`, b.name)));
  if (!builds.length) sel.append(new Option("No builds served (start serve.py with --build)", ""));
  showBuildMeta();
}

function showBuildMeta() {
  const b = builds.find((x) => x.name === $("build").value);
  $("build-meta").textContent = b
    ? b.parts.map((p) => `${p.file} @0x${p.offset.toString(16)} ${(p.size / 1024).toFixed(0)} KB, built ${new Date(p.mtime * 1000).toLocaleString()}`).join(" · ")
    : "";
}

async function flash(buildName, full, say = log) {
  const build = builds.find((b) => b.name === buildName);
  if (!build) throw new Error(`no build named ${buildName}`);
  const parts = build.parts.filter((p) => full || p.scope === "app");
  if (!parts.some((p) => p.file === "firmware.bin")) throw new Error("build has no firmware.bin");
  if (!full && !parts.some((p) => p.file === "boot_app0.bin")) say("! boot_app0.bin not served; device may keep booting the other app slot");
  const fileArray = [];
  for (const p of parts) {
    const r = await fetch(`api/builds/${build.name}/${p.file}`);
    if (!r.ok) throw new Error(`fetching ${p.file}: ${r.status}`);
    fileArray.push({ data: new Uint8Array(await r.arrayBuffer()), address: p.offset });
  }
  const port = dev.port;
  if (!port) throw new Error("device not connected");
  await dev.close();
  setFlashing(true);
  const transport = new Transport(port, false);
  const loader = new ESPLoader({
    transport, baudrate: BAUD,
    terminal: { clean() {}, writeLine: (t) => say(`flash: ${t}`), write: () => {} },
  });
  const prog = $("flash-progress");
  try {
    say(`flash: chip ${await loader.main()}`);
    await loader.writeFlash({
      fileArray, flashMode: "keep", flashFreq: "keep", flashSize: "keep", eraseAll: false, compress: true,
      reportProgress: (i, written, total) => { prog.value = ((i + written / total) / fileArray.length) * 100; },
    });
    await loader.after("hard_reset");
    say(`flash: wrote ${parts.map((p) => p.file).join(", ")}; restarting`);
  } finally {
    try { await transport.disconnect(); } catch { /* port went away on reset */ }
    setFlashing(false);
  }
  // USB-JTAG re-enumerates on reset: reopen the port when it returns.
  if (!(await openFirstKnownPort(20000))) throw new Error("flashed, but device did not come back; reconnect by hand");
  say("flash: device reconnected");
}

// ---------------------------------------------------------------- scenario

const scenarioDev = {
  send: (l) => dev.send(l),
  counts: () => ({ ...dev.counts }),
  waitFor: (t, n, ms) => dev.waitFor(t, n, ms),
  saveFrame: saveCapture,
};

async function runScenarioText(text, say = log) {
  const steps = parseScenario(text);
  await runScenario(steps, scenarioDev, (m) => say(`# ${m}`));
  say(`# scenario done: ${steps.length} steps`);
}

// ---------------------------------------------------------------- remote control bridge

async function runBridge(cmd) {
  switch (cmd.op) {
    case "send":
      return dev.sendExpect(cmd.line, cmd.expect, cmd.waitMs ?? 2000);
    case "frame": {
      const frame = await captureFrame();
      const blob = await pngBlob(renderFrame(frame, cmd.rotate ?? 0));
      const bytes = new Uint8Array(await blob.arrayBuffer());
      let bin = "";
      for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
      return { header: frame.header, png: btoa(bin) };
    }
    case "flash": {
      const out = [];
      await flash(cmd.build, !!cmd.full, (t) => { out.push(t); log(t); });
      return { log: out };
    }
    case "scenario": {
      const out = [];
      await runScenarioText(cmd.text, (t) => { out.push(t); log(t); });
      return { log: out };
    }
    case "reconnect":
      if (dev.isOpen) await dev.close();
      return { connected: await openFirstKnownPort(10000) };
    default:
      throw new Error(`unknown op ${cmd.op}`);
  }
}

async function bridgeLoop() {
  for (;;) {
    try {
      const r = await fetch(`api/bridge/poll?wait=20&connected=${dev.isOpen ? 1 : 0}`);
      if (!r.ok) throw new Error(String(r.status));
      setBridge("on");
      const cmd = await r.json();
      if (!cmd.id) continue;
      setBridge("busy", cmd.op);
      log(`# remote: ${cmd.op} ${cmd.line ?? cmd.build ?? ""}`);
      let res;
      try {
        res = { id: cmd.id, ok: true, result: await runBridge(cmd) };
      } catch (e) {
        res = { id: cmd.id, ok: false, error: String(e.message || e) };
        log(`! remote ${cmd.op} failed: ${res.error}`);
      }
      await fetch("api/bridge/result", { method: "POST", body: JSON.stringify(res) });
      setBridge("on");
    } catch {
      setBridge("off");
      await sleep(3000);
    }
  }
}

// ---------------------------------------------------------------- UI wiring

const deviceControls = () => [
  $("disconnect"), $("ping"), $("info"), $("reset"), $("send"), $("capture"), $("auto-dump"),
  $("flash-app"), $("flash-full"), $("run-scenario"), ...document.querySelectorAll("#press-buttons button"),
];

function setConnected(on) {
  const pill = $("conn-state");
  pill.textContent = on ? "Device connected" : "Not connected";
  pill.className = `pill ${on ? "on" : "off"}`;
  for (const el of deviceControls()) el.disabled = !on;
  $("connect").disabled = on;
}

function setFlashing(on) {
  $("flash-progress").hidden = !on;
  $("flash-progress").value = 0;
  const pill = $("conn-state");
  if (on) { pill.textContent = "Flashing"; pill.className = "pill busy"; }
}

function setBridge(state, op = "") {
  const pill = $("bridge-state");
  pill.textContent = { on: "Remote control ready", busy: `Remote: ${op}`, off: "Remote control offline" }[state];
  pill.className = `pill ${state}`;
}

async function guard(fn) {
  try { await fn(); } catch (e) { log(`! ${e.message || e}`); }
}

function wire() {
  $("connect").onclick = () => guard(async () => {
    const port = await navigator.serial.requestPort({ filters: [{ usbVendorId: ESPRESSIF_VID }] });
    await dev.open(port);
  });
  $("disconnect").onclick = () => guard(() => dev.close());
  $("ping").onclick = () => guard(() => dev.send("ping"));
  $("info").onclick = () => guard(() => dev.send("info"));
  $("reset").onclick = () => guard(async () => {
    await dev.send("reset");
    await sleep(500);
    await dev.close();
    await openFirstKnownPort(15000);
  });
  for (const b of document.querySelectorAll("#press-buttons button")) {
    b.onclick = () => guard(() => dev.send(`press ${b.dataset.btn}`));
  }
  $("send-form").onsubmit = (ev) => {
    ev.preventDefault();
    const line = $("send-line").value.trim();
    if (line) guard(() => dev.send(line));
  };
  $("capture").onclick = () => guard(captureFrame);
  $("auto-dump").onchange = (ev) => guard(() => dev.send(`dump auto ${ev.target.checked ? "on" : "off"}`));
  $("rotate").onchange = () => { if (dev.lastFrame) showFrame(dev.lastFrame); };
  $("build").onchange = showBuildMeta;
  $("flash-app").onclick = () => guard(() => flash($("build").value, false));
  $("flash-full").onclick = () => guard(async () => {
    if (confirm("Flash bootloader, partition table and app? Settings stored on the device stay unless the layout changed.")) {
      await flash($("build").value, true);
    }
  });
  $("scenario-file").onchange = async (ev) => {
    const f = ev.target.files[0];
    if (f) $("scenario-text").value = await f.text();
  };
  $("run-scenario").onclick = () => guard(() => runScenarioText($("scenario-text").value));
  $("hide-heap").onchange = redrawLog;
  $("clear-log").onclick = () => { logLines.length = 0; redrawLog(); };

  navigator.serial.addEventListener("connect", () => { if (!dev.isOpen && !dev.closing) guard(() => openFirstKnownPort()); });
  navigator.serial.addEventListener("disconnect", () => { if (!dev.closing) setConnected(false); });
}

if (!("serial" in navigator)) {
  $("unsupported").hidden = false;
  $("connect").disabled = true;
} else {
  wire();
  setConnected(false);
  openFirstKnownPort();
}
loadBuilds();
bridgeLoop();
