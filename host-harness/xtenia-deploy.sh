#!/usr/bin/env bash
# One-shot deploy: flash firmware + push manifest of files to SD over USB-CDC.
# No WiFi handoff required.
#
# A deploy-spec is a YAML file describing what to flash and what to push:
#
#   fork: snapix
#   env:  dev_harness
#
#   wifi:
#     # generates /.snapix/wifi.bin via wifibin.py
#     networks:
#       - { ssid: "MyHomeNet",      password: "hunter2"   }
#       - { ssid: "PhoneHotspot",   password: "letmein"   }
#
#   files:
#     # local → remote pairs to push to the SD card
#     - local: /tmp/literata-fonts/light-literata-body.theme
#       remote: /config/themes/light-literata-body.theme
#     - local: /tmp/literata-fonts/literata-12/regular.epdfont
#       remote: /config/fonts/literata-12/regular.epdfont
#     # ... etc
#
# Usage:
#   xtenia-deploy.sh deploy-spec.yaml
#   xtenia-deploy.sh deploy-spec.yaml --skip-flash    (push files only)
#   xtenia-deploy.sh deploy-spec.yaml --skip-files    (flash only)
#
# Requires: yq (or python3 + PyYAML), pio, the existing harness scripts.

set -euo pipefail

SPEC=${1:?usage: $0 <deploy-spec.yaml> [--skip-flash|--skip-files]}
shift || true
SKIP_FLASH=0
SKIP_FILES=0
for arg in "$@"; do
  case "$arg" in
    --skip-flash) SKIP_FLASH=1 ;;
    --skip-files) SKIP_FILES=1 ;;
    *) echo "unknown arg: $arg" >&2; exit 2 ;;
  esac
done

if [[ ! -f "$SPEC" ]]; then echo "spec not found: $SPEC" >&2; exit 2; fi

HERE=$(cd "$(dirname "$0")" && pwd)
WORKSPACE=$(cd "$HERE/../.." && pwd)
TMPDIR=$(mktemp -d)
trap "rm -rf $TMPDIR" EXIT

# ---- parse spec via python (more reliable than yq) -----------------------
parse() {
  python3 - "$SPEC" "$@" <<'PY'
import sys, yaml, json
spec = yaml.safe_load(open(sys.argv[1]))
field = sys.argv[2]
if field == "fork":
    print(spec.get("fork", "snapix"))
elif field == "env":
    print(spec.get("env", "dev_harness"))
elif field == "files":
    for f in spec.get("files", []):
        print(f"{f['local']}\t{f['remote']}")
elif field == "wifi-json":
    json.dump(spec.get("wifi", {}), sys.stdout)
PY
}

FORK=$(parse fork)
ENV=$(parse env)
echo ">> deploy: fork=$FORK env=$ENV  (spec=$SPEC)"

# ---- 1) flash firmware ---------------------------------------------------
if (( SKIP_FLASH == 0 )); then
  echo ">> step 1: flash $FORK ($ENV)"
  "$HERE/xteink-flash.sh" "$FORK" "$ENV"
else
  echo ">> step 1: flash skipped"
fi

# ---- 2) generate wifi.bin from spec, queue it as a file to push ---------
WIFI_JSON=$(parse wifi-json)
if [[ -n "$WIFI_JSON" && "$WIFI_JSON" != "{}" && "$WIFI_JSON" != "null" ]]; then
  WIFI_SPEC=$TMPDIR/wifi.json
  echo "$WIFI_JSON" > "$WIFI_SPEC"
  echo ">> step 2: generating wifi.bin from spec"
  python3 "$HERE/wifibin.py" "$WIFI_SPEC" -o "$TMPDIR/wifi.bin"
  WIFI_LOCAL=$TMPDIR/wifi.bin
else
  echo ">> step 2: no wifi block in spec; skipping wifi.bin"
  WIFI_LOCAL=""
fi

# ---- 3) push files ------------------------------------------------------
if (( SKIP_FILES == 0 )); then
  echo ">> step 3: pushing files via USB-CDC"

  PAIRS=()
  if [[ -n "$WIFI_LOCAL" ]]; then
    PAIRS+=( "$WIFI_LOCAL" "/.snapix/wifi.bin" )
  fi

  while IFS=$'\t' read -r local remote; do
    [[ -z "$local" ]] && continue
    PAIRS+=( "$local" "$remote" )
  done < <(parse files)

  if [[ ${#PAIRS[@]} -eq 0 ]]; then
    echo "   no files to push"
  else
    python3 "$HERE/_upload_via_usb.py" --port /dev/xteink --pairs "${PAIRS[@]}"
  fi
else
  echo ">> step 3: file push skipped"
fi

echo ">> done"
