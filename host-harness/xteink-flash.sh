#!/usr/bin/env bash
# Flash a Xtenia X4 firmware fork with pre-flight checks.
#
# Usage:
#   xteink-flash.sh <fork> [<env>]
#       fork: directory under /home/ra/code/xtenia/ (e.g. snapix)
#       env:  PIO env (default: dev_harness)
#
# Behavior:
#   1. Resolve fork dir; abort if missing or no platformio.ini.
#   2. Verify /dev/xteink exists and is writable. If not, poll for up to
#      WAIT_SECS (default 30) with a clear message; if still missing, exit.
#   3. Invoke pio run -e <env> -t upload --upload-port /dev/xteink.
#   4. After flash, poll for /dev/xteink to come back (post-reset
#      re-enumeration) and report device version via a ping probe.

set -euo pipefail

WAIT_SECS=${WAIT_SECS:-30}
WORKSPACE=/home/ra/code/xtenia
PORT=/dev/xteink

if [[ "${1-}" == "" || "${1-}" == "-h" || "${1-}" == "--help" ]]; then
  sed -n '2,12p' "$0" | sed 's/^# \?//'
  exit 0
fi

FORK="$1"
ENV_NAME="${2:-dev_harness}"
FORK_DIR="$WORKSPACE/$FORK"

if [[ ! -d "$FORK_DIR" ]]; then
  echo "✗ no such fork: $FORK_DIR" >&2
  echo "   available:" >&2
  ls -1 "$WORKSPACE" | grep -vE '^(\.|tools|measurements|readme-club-mirror|NOTES|hyperparameters)' | sed 's/^/     /' >&2
  exit 1
fi
if [[ ! -f "$FORK_DIR/platformio.ini" ]]; then
  echo "✗ $FORK_DIR has no platformio.ini" >&2
  exit 1
fi

# ---- pre-flight: device present & writable ----
wait_for_device() {
  local label="$1"
  if [[ -e "$PORT" && -w "$PORT" ]]; then
    return 0
  fi
  echo "  $label  (polling for ${WAIT_SECS}s — tap the X4 power button if it's asleep)"
  local end=$(( SECONDS + WAIT_SECS ))
  while (( SECONDS < end )); do
    if [[ -e "$PORT" && -w "$PORT" ]]; then
      echo "  ✓ device present at $PORT"
      return 0
    fi
    sleep 0.5
  done
  echo "✗ $PORT did not appear within ${WAIT_SECS}s" >&2
  echo "   Diagnostics:" >&2
  echo "     ttyACM:  $(ls /dev/ttyACM* 2>/dev/null || echo 'none')" >&2
  echo "     lsusb:   $(lsusb | grep 303a || echo 'no Espressif device on bus')" >&2
  echo "     Try: different USB-C cable / different port / power-button hold for hard reset" >&2
  return 1
}

echo ">> pre-flight: checking $PORT"
if ! wait_for_device "✗ $PORT not present"; then
  exit 2
fi

# Probe-ping (best-effort) so we can record the OLD firmware identity
# before we overwrite it. Helps the operator notice if the wrong fork
# was running.
echo ">> probing pre-flash firmware identity"
python3 - <<'PYPROBE' || echo "   (no PONG; either pre-flash firmware lacks the harness or device is in a non-app state)"
import serial, time, sys
try:
    s = serial.Serial("/dev/xteink", 921600, timeout=0.4)
    time.sleep(0.2)
    s.read(8192)
    s.write(b"ping\n"); s.flush()
    deadline = time.time() + 2
    out = b""
    while time.time() < deadline:
        c = s.read(1024)
        if c: out += c
        if b"PONG" in out: break
    if b"PONG" in out:
        line = next(l for l in out.decode("utf-8", errors="replace").splitlines() if l.startswith("PONG"))
        print(f"   pre-flash: {line}")
    else:
        sys.exit(1)
except Exception as e:
    print(f"   probe error: {e}")
    sys.exit(1)
PYPROBE

# ---- flash ----
echo ">> flashing $FORK ($ENV_NAME) -> $PORT"
cd "$FORK_DIR"
if ! pio run -e "$ENV_NAME" -t upload --upload-port "$PORT"; then
  echo "✗ flash FAILED. Common causes:" >&2
  echo "   - device entered deep sleep mid-flash (tap power, retry)" >&2
  echo "   - cable lost contact" >&2
  echo "   - firmware refused reset (hold power 10s, retry)" >&2
  exit 3
fi

# ---- post-flash: wait for re-enumeration & confirm boot ----
echo ">> waiting for post-flash re-enumeration"
sleep 1.5
if ! wait_for_device "  re-enumeration delayed"; then
  echo "⚠ flash succeeded but device hasn't reappeared. May still boot — try \`watch\` in a moment." >&2
  exit 0  # not a failure of this script
fi

sleep 2.0  # let boot settle through display init
echo ">> verifying new firmware responds"
python3 - <<'PYVERIFY' || true
import serial, time
s = serial.Serial("/dev/xteink", 921600, timeout=0.4)
time.sleep(0.5); s.read(8192)
s.write(b"ping\n"); s.flush()
deadline = time.time() + 4
out = b""
while time.time() < deadline:
    c = s.read(1024)
    if c: out += c
    if b"PONG" in out: break
if b"PONG" in out:
    line = next(l for l in out.decode("utf-8", errors="replace").splitlines() if l.startswith("PONG"))
    print(f"   ✓ post-flash: {line}")
else:
    print("   (no PONG yet — firmware may still be booting; try watch later)")
PYVERIFY

echo ">> done"
