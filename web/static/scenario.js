// Scenario files: the same step list host-harness/xtenia_harness.py runs, as JSON
// or the YAML subset those files use (one "- key: value" or "- { k: v }" per step).

function scalar(raw) {
  const s = raw.trim();
  if (s === "") return "";
  if (/^".*"$/.test(s) || /^'.*'$/.test(s)) return s.slice(1, -1);
  if (/^-?\d+(\.\d+)?$/.test(s)) return Number(s);
  return s;
}

function splitTopLevel(s) {
  const parts = [];
  let depth = 0, quote = null, cur = "";
  for (const ch of s) {
    if (quote) { if (ch === quote) quote = null; cur += ch; continue; }
    if (ch === '"' || ch === "'") { quote = ch; cur += ch; continue; }
    if (ch === "{") depth++;
    if (ch === "}") depth--;
    if (ch === "," && depth === 0) { parts.push(cur); cur = ""; continue; }
    cur += ch;
  }
  if (cur.trim()) parts.push(cur);
  return parts;
}

function value(raw) {
  const s = raw.trim();
  if (s.startsWith("{") && s.endsWith("}")) return mapping(s.slice(1, -1));
  return scalar(s);
}

function mapping(body) {
  const out = {};
  for (const part of splitTopLevel(body)) {
    const c = part.indexOf(":");
    if (c < 0) throw new Error(`bad mapping entry: ${part.trim()}`);
    out[part.slice(0, c).trim()] = value(part.slice(c + 1));
  }
  return out;
}

export function parseScenario(text) {
  const t = text.trim();
  if (t.startsWith("[")) return JSON.parse(t);
  const steps = [];
  text.split("\n").forEach((line, n) => {
    const s = line.replace(/\s+#.*$/, "").trimEnd();
    if (!s.trim() || s.trim().startsWith("#")) return;
    const m = s.match(/^-\s+(.*)$/);
    if (!m) throw new Error(`line ${n + 1}: expected "- step", got: ${s.trim()}`);
    const body = m[1].trim();
    if (body.startsWith("{")) steps.push(value(body));
    else if (body.includes(":")) steps.push(mapping(body));
    else steps.push(scalar(body));
  });
  return steps;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// dev: { send(line), waitFor(type, sinceCount, timeoutMs), counts(), saveFrame(name, frame) }
export async function runScenario(steps, dev, log = () => {}) {
  let frameIdx = 0;
  const ops = {
    press: (b) => dev.send(`press ${b}`),
    release: (b) => dev.send(`release ${b}`),
    hold: (a) => dev.send(`hold ${a.btn} ${a.ms ?? 200}`),
    sleep_ms: (ms) => sleep(Number(ms)),
    mark: (l) => dev.send(`mark ${l}`),
    dump_fb: () => dev.send("dump fb"),
    dump_auto: (s) => dev.send(`dump auto ${s}`),
    profile_mark: (s) => dev.send(`profile mark ${s}`),
    profile_sample: (a) => dev.send(a.state === "on" ? `profile sample on ${a.hz ?? 1000}` : "profile sample off"),
    wait_refresh: async (n) => {
      const since = dev.counts().refresh;
      await dev.waitFor("refresh", since + (Number(n) || 1), 30000);
    },
    capture_frame: async (arg) => {
      const since = dev.counts().frame;
      const frame = await dev.waitFor("frame", since + 1, 30000);
      const tpl = typeof arg === "string" ? arg : arg.out;
      const name = tpl.replace(/^out=/, "").replace(/\{i(:0?(\d+)d)?\}/, (_, __, w) => String(frameIdx).padStart(Number(w || 0), "0"));
      await dev.saveFrame(name, frame, typeof arg === "object" ? arg.rotate : undefined);
      frameIdx++;
    },
  };
  for (const [i, step] of steps.entries()) {
    if (typeof step === "string") { log(`step ${i + 1}: ${step}`); await dev.send(step); continue; }
    for (const [op, arg] of Object.entries(step)) {
      if (!ops[op]) throw new Error(`step ${i + 1}: unknown op "${op}"`);
      log(`step ${i + 1}: ${op} ${typeof arg === "object" ? JSON.stringify(arg) : arg}`);
      await ops[op](arg);
    }
  }
}
