#!/usr/bin/env bash
# SSD health for the perimeter dashboard (Settings → Jetson health), on the Jetson HOST (root): the reader + a daily
# timer (and 5 min after boot); the first reading is taken now. Read-only on the disk; safe to run again.
#   sudo bash setup.sh [data-dir]          (install.sh runs it)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); DATA=${1:-/home/nvidia/PERIMETER_data}
install -D -m 755 "$HERE/ssd_health.py" /usr/local/lib/trinetra/perimeter-ssd-health.py
sed "s#{{DATA}}#$DATA#" "$HERE/perimeter-health.service" > /etc/systemd/system/perimeter-health.service
cp "$HERE/perimeter-health.timer" /etc/systemd/system/perimeter-health.timer
systemctl daemon-reload
systemctl enable --now perimeter-health.timer >/dev/null 2>&1
systemctl start perimeter-health.service || true
if python3 -c "import json,sys; sys.exit(0 if json.load(open('$DATA/ssd_health.json')).get('ok') else 1)" 2>/dev/null; then
  echo "[health] SSD health read (daily at 03:30 and 5 min after boot)"
else
  echo "[health] NOTE: the SSD health could not be read ($(python3 -c "import json; print(json.load(open('$DATA/ssd_health.json')).get('error'))" 2>/dev/null)) — the rest of Jetson health still works"
fi
