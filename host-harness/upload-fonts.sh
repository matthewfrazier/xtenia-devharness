#!/usr/bin/env bash
# Push generated font files to a snapix X4 over its built-in WiFi web server.
#
# Prerequisite on the X4:
#   Settings → Network → WiFi Hotspot/Web Server  (start hotspot + web server)
#   Connect this host's WiFi to the hotspot SSID snapix shows on screen
#   Note the IP shown in snapix's network UI (typically 192.168.4.1 in AP mode)
#
# Usage:
#   upload-fonts.sh <snapix-ip>

set -euo pipefail
IP="${1:?usage: $0 <snapix-ip>}"
BASE="http://${IP}"

echo ">> probing $BASE"
curl -fsSL --max-time 5 "$BASE/" -o /dev/null && echo "   reachable" || {
  echo "   NOT REACHABLE — check WiFi connection + IP" >&2; exit 1; }

upload() {
  local local_path="$1"
  local remote_path="$2"
  local sz=$(stat -c %s "$local_path")
  echo ">> $remote_path  ($sz B)"
  curl -fsSL --max-time 30 \
       -X POST "${BASE}/upload?path=${remote_path}" \
       --data-binary "@${local_path}" \
       -o /dev/null && echo "   ok" || echo "   FAILED" >&2
}

cd /tmp/literata-fonts
for sz in 12 14 16 18 20; do
  upload "literata-${sz}/regular.epdfont" "/config/fonts/literata-${sz}/regular.epdfont"
done
upload "light-literata-body.theme" "/config/themes/light-literata-body.theme"

echo
echo ">> uploads complete. On the device:"
echo "   Settings → Theme → Light Literata Body"
echo "   (or rescan themes if it doesn't appear)"
