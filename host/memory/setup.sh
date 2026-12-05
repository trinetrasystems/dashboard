#!/usr/bin/env bash
# Free memory for TensorRT engine builds, on the Jetson HOST (root). On a Jetson the CPU and GPU share the RAM and
# TensorRT counts the Linux file cache as used: with GBs of cache (recordings, frames, images read earlier) an engine
# build sees ~0.3 GB "free" and fails ("Device memory is insufficient", Error Code 10). The dashboard writes
# <data>/ds/run/drop_caches.request before every build; this path unit then frees the cache (sync + drop_caches 3).
#   sudo bash setup.sh [data-dir]          (install.sh runs it; safe to run again)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); DATA=${1:-/home/nvidia/PERIMETER_data}
mkdir -p "$DATA/ds/run"
for u in perimeter-dropcache.path perimeter-dropcache.service; do
  sed "s#{{DATA}}#$DATA#g" "$HERE/$u" > "/etc/systemd/system/$u"
done
systemctl daemon-reload
systemctl enable --now perimeter-dropcache.path >/dev/null 2>&1
echo "[memory] file cache freed before every engine build (perimeter-dropcache.path)"
