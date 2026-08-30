#!/usr/bin/env bash
# Push files to the X4's SD over USB-CDC using the harness `write` command.
# No WiFi required.
#
# Usage:
#   upload-via-usb.sh                    # uploads default Literata bundle
#   upload-via-usb.sh <local> <remote>   # single-file upload
set -euo pipefail

PORT=${PORT:-/dev/xteink}
PY=$(realpath "$(dirname "$0")/_upload_via_usb.py")

if [[ "$#" -eq 2 ]]; then
  python3 "$PY" --port "$PORT" --pair "$1" "$2"
  exit $?
fi

# Default bundle: Literata reader fonts + theme
cd /tmp/literata-fonts || { echo "no /tmp/literata-fonts; generate first" >&2; exit 1; }

PAIRS=()
for sz in 12 14 16 18 20; do
  PAIRS+=( "literata-${sz}/regular.epdfont" "/config/fonts/literata-${sz}/regular.epdfont" )
done
PAIRS+=( "light-literata-body.theme" "/config/themes/light-literata-body.theme" )

python3 "$PY" --port "$PORT" --pairs "${PAIRS[@]}"
