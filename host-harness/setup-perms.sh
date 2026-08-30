#!/usr/bin/env bash
# One-time perms setup for flashing + monitoring the X4 over /dev/ttyACM*.
# Run with: sudo bash tools/host-harness/setup-perms.sh
#
# Does two things:
#   1. Adds the invoking user to the `dialout` group (durable; effective after
#      next login).
#   2. chmods any currently-present ttyACM* device 666 (immediate effect for
#      the current session — survives until reboot or replug).

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "this script needs root; re-run with: sudo bash $0" >&2
  exit 1
fi

# Resolve the actual invoking user (not root).
TARGET_USER="${SUDO_USER:-$USER}"
if [[ -z "$TARGET_USER" || "$TARGET_USER" == "root" ]]; then
  echo "could not determine the non-root user to add to dialout; aborting" >&2
  exit 1
fi

echo ">> adding $TARGET_USER to dialout"
if id -nG "$TARGET_USER" | tr ' ' '\n' | grep -qx dialout; then
  echo "   already in dialout"
else
  usermod -aG dialout "$TARGET_USER"
  echo "   done — log out + log back in (or run \`newgrp dialout\`) to pick up"
fi

echo ">> chmodding any present ttyACM*"
shopt -s nullglob
nodes=(/dev/ttyACM*)
if (( ${#nodes[@]} == 0 )); then
  echo "   no /dev/ttyACM* present right now (X4 not enumerated?)"
else
  for n in "${nodes[@]}"; do
    chmod 666 "$n"
    ls -la "$n"
  done
fi

echo ">> done"
