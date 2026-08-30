#!/usr/bin/env bash
# One-time install of the Xteink X4 udev rule. After this you no longer
# need setup-perms.sh; replugging the X4 (or rebooting it during a flash)
# auto-grants rw to anyone on the box (MODE=0666) and creates a stable
# /dev/xteink symlink.
#
# Run with: sudo bash tools/host-harness/install-udev.sh

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "needs root; sudo bash $0" >&2
  exit 1
fi

SRC="$(cd "$(dirname "$0")" && pwd)/99-xtenia-x4.rules"
DST=/etc/udev/rules.d/99-xtenia-x4.rules

if [[ ! -f "$SRC" ]]; then
  echo "rule file missing: $SRC" >&2
  exit 1
fi

echo ">> installing $DST"
install -m 644 "$SRC" "$DST"

echo ">> reloading udev rules"
udevadm control --reload-rules

# Find any currently-attached X4 device and re-trigger only those nodes.
# Narrow by sysfs attr match; works whether or not the device is currently
# at /dev/ttyACM0. Errors are tolerated since 'no match' is fine.
echo ">> re-triggering attached 303a:1001 devices (if any)"
mapfile -t paths < <(udevadm trigger --verbose --dry-run \
  --attr-match=idVendor=303a --attr-match=idProduct=1001 2>/dev/null || true)
if [[ ${#paths[@]} -eq 0 ]]; then
  echo "   (no attached X4 found — rule will apply on next plug-in)"
else
  for p in "${paths[@]}"; do
    udevadm trigger --action=change "$p" 2>/dev/null || true
  done
  udevadm settle --timeout=2 || true
fi

echo ">> done. effects:"
echo "   - GROUP=dialout MODE=0666 (anyone on the box can rw)"
echo "   - stable symlink: /dev/xteink → /dev/ttyACM<N>"
echo
ls -la /dev/ttyACM* /dev/xteink 2>/dev/null || \
  echo "   (no /dev/ttyACM* present right now — plug or wake the X4)"
