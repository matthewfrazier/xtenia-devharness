#!/usr/bin/env bash
# Replicate the dev_harness integration across multiple forks.
# Run from /home/ra/code/xtenia/. Pass fork names (relative dirs).
#
# This is a *guide* not a one-button automation: the per-fork code paths
# differ enough that the actual edits need a human (or LLM) eye. The
# script: (1) creates the xtenia/devharness branch, (2) adds the lib_deps
# entry, (3) tries to add the env block to platformio.ini, then (4)
# prints the remaining manual steps.
#
# The harness library is symlinked from this workspace; no copy needed.

set -euo pipefail

XTENIA_ROOT=/home/ra/code/xtenia
LIB_PATH="$XTENIA_ROOT/tools/firmware-lib/xtenia-devharness"

if [ "$#" -lt 1 ]; then
  echo "usage: $0 <fork-dir> [<fork-dir>...]"
  echo "available forks:"
  for d in "$XTENIA_ROOT"/*/; do
    [ -f "${d}platformio.ini" ] && echo "  $(basename "$d")"
  done
  exit 1
fi

for fork in "$@"; do
  cd "$XTENIA_ROOT/$fork"
  echo "=== $fork ==="

  # 1. Branch.
  if git rev-parse --verify xtenia/devharness >/dev/null 2>&1; then
    git checkout xtenia/devharness
  else
    git checkout -b xtenia/devharness
  fi

  # 2. lib_deps. Already idempotent: check if the symlink path is referenced.
  if grep -q 'XteniaDevHarness=' platformio.ini; then
    echo "  lib_deps already has XteniaDevHarness; skipping"
  else
    # Insert before the first 'bblanchon' or 'links2004' line, or append.
    awk -v lib="  XteniaDevHarness=symlink://$LIB_PATH" '
      BEGIN { added=0 }
      /^  bblanchon/ && !added { print lib; added=1 }
      { print }
      END { if (!added) { print ""; print "; xtenia harness lib appended"; print "lib_deps = "; print lib } }
    ' platformio.ini > platformio.ini.new && mv platformio.ini.new platformio.ini
    echo "  lib_deps updated"
  fi

  # 3. dev_harness env block (idempotent).
  if grep -q '^\[env:dev_harness\]' platformio.ini; then
    echo "  [env:dev_harness] already present; skipping"
  else
    cat >> platformio.ini <<EOF

[env:dev_harness]
extends = base
build_flags =
  \${base.build_flags}
  -DENABLE_SERIAL_LOG
  -DLOG_LEVEL=2
  -DXTENIA_DEV_HARNESS=1
  -DXTH_FORK_NAME=\\"$fork\\"
upload_speed = 921600
monitor_speed = 921600
EOF
    echo "  [env:dev_harness] block appended"
  fi

  # 4. Surface the remaining manual edits.
  cat <<EOF
  manual edits remaining:
    src/main.cpp               include + harness().begin() + harness().loop() + popInjectedEvent
    src/MappedInputManager.{h,cpp}   inject* methods + synthetic state
    lib/hal/HalDisplay.cpp     onRefreshComplete() hook + autoDump emitFrame

  see tools/patches/INTEGRATION.md for the full template
  see crosspoint-reader/xtenia/devharness branch for a working example

EOF
  cd "$XTENIA_ROOT"
done
