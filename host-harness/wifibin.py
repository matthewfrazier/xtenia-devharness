#!/usr/bin/env python3
"""Generate snapix's /.snapix/wifi.bin from a YAML/JSON spec.

Format (snapix/src/network/WifiCredentialStore.cpp):
    [u8] WIFI_FILE_VERSION = 1
    [u8] count
    repeated count times:
      [u8] ssid_length
      [ssid_length B] ssid (plain)
      [u8] password_length
      [password_length B] password XOR-obfuscated with key "Papyrix"
                                  (yes the key bytes spell Papyrix; snapix
                                  inherited the obfuscation from upstream and
                                  the comment claims "Snapix" but the bytes
                                  are 0x50 0x61 0x70 0x79 0x72 0x69 0x78)

Spec input formats:

  YAML (preferred):
    networks:
      - ssid: "MyHomeNet"
        password: "hunter2"
      - ssid: "PhoneHotspot"
        password: "letmein"

  JSON: same shape.

Usage:
  wifibin.py spec.yaml > wifi.bin
  wifibin.py spec.yaml -o wifi.bin
  wifibin.py --decode existing-wifi.bin   # round-trip / inspection
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

OBFUSCATION_KEY = bytes([0x50, 0x61, 0x70, 0x79, 0x72, 0x69, 0x78])  # "Papyrix"
WIFI_FILE_VERSION = 1
SSID_MAX = 32
PWD_MAX = 64
NETWORK_MAX = 8


def xor(data: bytes) -> bytes:
    return bytes(b ^ OBFUSCATION_KEY[i % len(OBFUSCATION_KEY)]
                 for i, b in enumerate(data))


def encode(networks: list[dict]) -> bytes:
    if len(networks) > NETWORK_MAX:
        raise SystemExit(f"too many networks: {len(networks)} > {NETWORK_MAX}")
    out = bytearray()
    out.append(WIFI_FILE_VERSION)
    out.append(len(networks))
    for net in networks:
        ssid = net["ssid"].encode("utf-8")
        pwd = net.get("password", "").encode("utf-8")
        if len(ssid) > SSID_MAX:
            raise SystemExit(f"ssid too long: {len(ssid)} > {SSID_MAX}: {net['ssid']}")
        if len(pwd) > PWD_MAX:
            raise SystemExit(f"password too long: {len(pwd)} > {PWD_MAX}: {net['ssid']}")
        out.append(len(ssid))
        out += ssid
        out.append(len(pwd))
        out += xor(pwd)
    return bytes(out)


def decode(blob: bytes) -> list[dict]:
    """Round-trip / inspection helper. Returns plaintext."""
    if len(blob) < 2:
        raise SystemExit("file too short")
    if blob[0] != WIFI_FILE_VERSION:
        raise SystemExit(f"unknown version: {blob[0]}")
    count = blob[1]
    pos = 2
    out = []
    for i in range(count):
        if pos >= len(blob):
            raise SystemExit(f"truncated at network {i}")
        slen = blob[pos]; pos += 1
        ssid = blob[pos:pos + slen].decode("utf-8", "replace"); pos += slen
        plen = blob[pos]; pos += 1
        pwd = xor(blob[pos:pos + plen]).decode("utf-8", "replace"); pos += plen
        out.append({"ssid": ssid, "password": pwd})
    return out


def load_spec(path: Path) -> list[dict]:
    text = path.read_text()
    if path.suffix in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError:
            raise SystemExit("install PyYAML or use a .json spec")
        spec = yaml.safe_load(text)
    elif path.suffix == ".json":
        spec = json.loads(text)
    else:
        raise SystemExit(f"unknown spec extension: {path.suffix}")
    return spec.get("networks", spec) if isinstance(spec, dict) else spec


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("spec", nargs="?", help="path to YAML/JSON network spec")
    g.add_argument("--decode", help="decode an existing wifi.bin and print networks")
    ap.add_argument("-o", "--output",
                    help="write wifi.bin here (default: stdout)")
    args = ap.parse_args()

    if args.decode:
        nets = decode(Path(args.decode).read_bytes())
        for n in nets:
            print(f"  ssid={n['ssid']!r} password={n['password']!r}")
        return

    networks = load_spec(Path(args.spec))
    blob = encode(networks)
    if args.output and args.output != "-":
        Path(args.output).write_bytes(blob)
        print(f"wrote {len(blob)} B → {args.output} ({len(networks)} networks)",
              file=sys.stderr)
    else:
        sys.stdout.buffer.write(blob)


if __name__ == "__main__":
    main()
