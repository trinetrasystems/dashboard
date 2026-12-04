#!/usr/bin/env bash
# Relay outputs on the 40-pin header for the perimeter alerts, on the Jetson HOST (root): the agent service only.
#   sudo bash setup.sh [data-dir]          (install.sh runs it; safe to run again)
# It changes NO pinmux and NO boot setting. On JetPack 6 the header pins come up as inputs (output driver off); the
# agent reports that ("needs pinmux") and the GPIO / Relay tab says what to do:
#   permanent : sudo bash /usr/local/lib/trinetra/gpio-pinmux.sh <pins…>  then reboot   (only with the user's OK)
#   for now   : the tab's "Unlock the pins now" switch (Trinetra team; lost at every boot, redone by the agent)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); DATA=${1:-/home/nvidia/PERIMETER_data}
log() { echo "[gpio] $*"; }
if ! ls /dev/gpiochip* >/dev/null 2>&1; then
  log "no GPIO chip on this machine — relay outputs not set up"; exit 0
fi
if ! grep -qa "tegra234" /proc/device-tree/compatible 2>/dev/null; then
  log "not a Jetson Orin (tegra234) — relay outputs not set up (the pin table is for the Orin Nano / NX dev kit)"; exit 0
fi
install -D -m 755 "$HERE/perimeter-gpio.py" /usr/local/lib/trinetra/perimeter-gpio.py
install -D -m 755 "$HERE/gpio-pinmux.sh" /usr/local/lib/trinetra/gpio-pinmux.sh
sed "s#^Environment=PERIMETER_DATA=.*#Environment=PERIMETER_DATA=$DATA#" "$HERE/perimeter-gpio.service" > /etc/systemd/system/perimeter-gpio.service
mkdir -p "$DATA/gpio/requests"; chmod 700 "$DATA/gpio"
systemctl daemon-reload
systemctl enable perimeter-gpio.service >/dev/null
systemctl restart perimeter-gpio.service
sleep 3
systemctl is-active --quiet perimeter-gpio.service || { log "FAILED"; journalctl -u perimeter-gpio -n 20 --no-pager; exit 1; }
# the pad state of the header pins (read-only): how many still need the pinmux
NEEDS=$(python3 - "$DATA/gpio/status.json" <<'PY' 2>/dev/null || true
import json, sys, time
for _ in range(10):
    try:
        st = json.load(open(sys.argv[1])); break
    except Exception:
        time.sleep(1)
else:
    sys.exit()
need = sorted(int(k) for k, v in st["pins"].items() if v["pinmux"] == "needs")
print(" ".join(map(str, need)))
PY
)
if [ -n "$NEEDS" ]; then
  log "running (GPIO / Relay tab). NOTE: header pins still need the pinmux to drive a relay: $NEEDS"
  log "  permanent: sudo bash /usr/local/lib/trinetra/gpio-pinmux.sh <the pins you use>, then reboot (user's OK first)"
  log "  for now  : GPIO / Relay tab → Unlock the pins now"
else
  log "running (GPIO / Relay tab)"
fi
