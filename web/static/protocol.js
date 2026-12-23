// Streaming parser for the dev-harness wire protocol (PROTOCOL.md).
// Feed raw serial bytes; get back line events and decoded binary blocks.

const BINARY_HEADERS = [
  // F: frame dump, followed by bytes=N raw bytes, then "\nEND\n".
  { tag: "F:", type: "frame", sizeKey: "bytes", scale: 1 },
  // R_FILE: file read, followed by size=N raw bytes and a bare "\n".
  { tag: "R_FILE:", type: "file", sizeKey: "size", scale: 1 },
  // P: profile samples, followed by samples=N * 4 bytes, then "END".
  { tag: "P:", type: "profile", sizeKey: "samples", scale: 4 },
];

export function parseFields(text) {
  const fields = {};
  for (const tok of text.split(/\s+/)) {
    const eq = tok.indexOf("=");
    if (eq > 0) fields[tok.slice(0, eq)] = tok.slice(eq + 1);
  }
  return fields;
}

export class HarnessParser {
  constructor(onEvent) {
    this.onEvent = onEvent;
    this.lineBuf = [];
    this.block = null; // { type, header, fields, data, filled }
    this.skipTrailer = false; // swallow the blank line / END after a block
  }

  feed(bytes) {
    let i = 0;
    while (i < bytes.length) {
      if (this.block) {
        const b = this.block;
        const n = Math.min(bytes.length - i, b.data.length - b.filled);
        b.data.set(bytes.subarray(i, i + n), b.filled);
        b.filled += n;
        i += n;
        if (b.filled === b.data.length) {
          this.block = null;
          this.skipTrailer = true;
          this.onEvent({ type: b.type, header: b.header, fields: b.fields, data: b.data });
        }
        continue;
      }
      const byte = bytes[i++];
      if (byte === 0x0a) {
        this._line(new TextDecoder().decode(Uint8Array.from(this.lineBuf)).replace(/\r$/, ""));
        this.lineBuf = [];
      } else {
        this.lineBuf.push(byte);
      }
    }
  }

  _line(text) {
    if (this.skipTrailer) {
      if (text === "" || text === "END") return;
      this.skipTrailer = false;
    }
    for (const h of BINARY_HEADERS) {
      if (text.startsWith(h.tag)) {
        const fields = parseFields(text.slice(h.tag.length));
        const count = Number.parseInt(fields[h.sizeKey], 10);
        if (Number.isFinite(count) && count >= 0) {
          const data = new Uint8Array(count * h.scale);
          if (data.length === 0) {
            this.skipTrailer = true;
            this.onEvent({ type: h.type, header: text, fields, data });
          } else {
            this.block = { type: h.type, header: text, fields, data, filled: 0 };
          }
          return;
        }
      }
    }
    this.onEvent({ type: "line", text });
  }
}

// Render a 1-bpp MSB-first frame (0 = black) into RGBA pixels, optionally rotated.
export function frameToRgba(data, w, h, rotateDeg = 0) {
  const outW = rotateDeg % 180 === 0 ? w : h;
  const outH = rotateDeg % 180 === 0 ? h : w;
  const px = new Uint8ClampedArray(outW * outH * 4);
  const stride = Math.ceil(w / 8);
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const white = (data[y * stride + (x >> 3)] >> (7 - (x & 7))) & 1;
      let ox = x, oy = y;
      if (rotateDeg === 90) { ox = h - 1 - y; oy = x; }
      else if (rotateDeg === 180) { ox = w - 1 - x; oy = h - 1 - y; }
      else if (rotateDeg === 270) { ox = y; oy = w - 1 - x; }
      const o = (oy * outW + ox) * 4;
      const v = white ? 255 : 0;
      px[o] = px[o + 1] = px[o + 2] = v;
      px[o + 3] = 255;
    }
  }
  return { width: outW, height: outH, pixels: px };
}
