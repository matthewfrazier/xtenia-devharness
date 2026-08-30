#!/usr/bin/env bash
# Sweep the web-server download chunk size and report throughput for each.
#
# Answers "does a bigger transfer buffer actually buy anything on this
# hardware, and where does it stop paying" with measurements instead of
# intuition. Needs the temporary ?chunk= knob in handleDownload.
#
# Usage: sweep_download_chunk.sh <host> <device-path> [chunk sizes...]
set -uo pipefail

host=${1:?usage: sweep_download_chunk.sh <host> <device-path> [sizes...]}
path=${2:?usage: sweep_download_chunk.sh <host> <device-path> [sizes...]}
shift 2
sizes=("$@")
if [[ ${#sizes[@]} -eq 0 ]]; then
  sizes=(256 512 1024 1460 2048 2920 4096 8192)
fi

printf '%8s %12s %10s %12s\n' chunk bytes seconds B/s
for n in "${sizes[@]}"; do
  read -r size secs speed < <(
    curl -s -o /dev/null \
      -w '%{size_download} %{time_total} %{speed_download}\n' \
      --get --data-urlencode "path=$path" --data-urlencode "chunk=$n" \
      "http://$host/download"
  )
  printf '%8s %12s %10s %12.0f\n' "$n" "$size" "$secs" "$speed"
done
