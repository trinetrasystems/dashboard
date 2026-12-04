#!/usr/bin/env bash
# PERMANENT pinmux for relay outputs on the 40-pin header (Jetson Orin Nano / NX dev kit, JetPack 6) — run BY HAND,
# only with the user's OK: it adds a boot entry (jetson-io) and needs a reboot. Never run by install.sh / setup.sh.
#
#   sudo bash gpio-pinmux.sh 33 32 29            show what it would do (nothing is changed)
#   sudo bash gpio-pinmux.sh --apply 33 32 29    build /boot/trinetra-relay-pins.dtbo + the jetson-io boot entry
#   sudo reboot                                  the pins can drive a relay from then on
#
# What it does: a device-tree overlay for the chosen header pins with tristate off + input on (bidirectional GPIO) and
# the pull the pin has today (its resting level during boot stays the same) — the method of JetsonHacks'
# jetson-orin-gpio-patch (tested on JP 6.2 Orin Nano Super), applied with NVIDIA's jetson-io (config-by-hardware.py),
# which keeps the old boot entry. Undo: edit
# /boot/extlinux/extlinux.conf, set "DEFAULT primary" (the original entry), reboot. Research + sources:
# ~/Trinetra/plans/GPIO_RELAY_PLAN.md (laptop).
set -euo pipefail
APPLY=0; PINS_ASKED=()
for a in "$@"; do
  case "$a" in
    --apply) APPLY=1 ;;
    *[!0-9]*|'') echo "not a pin number: $a"; exit 2 ;;
    *) PINS_ASKED+=("$a") ;;
  esac
done
[ ${#PINS_ASKED[@]} -gt 0 ] || { sed -n '2,9p' "$0"; exit 2; }
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 2; }
declare -A GROUP=([7]=soc_gpio59_pac6 [11]=uart1_rts_pr4 [12]=soc_gpio41_ph7 [13]=spi3_sck_py0 [15]=soc_gpio39_pn1
  [16]=spi3_cs1_py4 [18]=spi3_cs0_py3 [19]=spi1_mosi_pz5 [21]=spi1_miso_pz4 [22]=spi3_miso_py1 [23]=spi1_sck_pz3
  [24]=spi1_cs0_pz6 [26]=spi1_cs1_pz7 [29]=soc_gpio32_pq5 [31]=soc_gpio33_pq6 [32]=soc_gpio19_pg6
  [33]=soc_gpio21_ph0 [35]=soc_gpio44_pi2 [36]=uart1_cts_pr5 [37]=spi3_mosi_py2 [38]=soc_gpio43_pi1 [40]=soc_gpio42_pi0)
COMPAT=$(tr '\0' '\n' < /proc/device-tree/compatible | sed '/^$/d')
echo "$COMPAT" | grep -q 'nvidia,p3767' || { echo "not a Jetson Orin Nano / NX module — the pin table is for it"; exit 1; }
command -v dtc >/dev/null || { echo "dtc missing: apt-get install device-tree-compiler"; exit 1; }
JIO=/opt/nvidia/jetson-io/config-by-hardware.py
[ -x "$JIO" ] || [ -f "$JIO" ] || { echo "jetson-io missing ($JIO)"; exit 1; }
CONF=/sys/kernel/debug/pinctrl/2430000.pinmux/pinconf-groups

NODES=""; TODO=()
for p in "${PINS_ASKED[@]}"; do
  g=${GROUP[$p]:-}; [ -n "$g" ] || { echo "pin $p is not a GPIO pin of the 40-pin header"; exit 2; }
  blk=$(awk -v g="($g):" '$2==g{f=1;next} f&&/^[0-9]+ \(/{exit} f' "$CONF" 2>/dev/null || true)
  tri=$(echo "$blk" | sed -n 's/^\s*tristate=//p'); pull=$(echo "$blk" | sed -n 's/^\s*pull=//p')
  [ "$tri" = 0 ] && { echo "pin $p ($g): can already drive (tristate=0) — skipped"; continue; }
  case "$pull" in 0|1|2) ;; *) pull=1 ;; esac          # unknown → pull-down (rests LOW)
  TODO+=("$p")
  NODES+="
				hdr40-pin$p {
					nvidia,pins = \"$g\";
					nvidia,tristate = <0x0>;
					nvidia,enable-input = <0x1>;
					nvidia,pull = <0x$pull>;
				};"
done
[ ${#TODO[@]} -gt 0 ] || { echo "nothing to do: every asked pin can drive already"; exit 0; }
CLIST=$(echo "$COMPAT" | sed 's/.*/"&"/' | paste -sd, - | sed 's/,/, /g')
DTS="/dts-v1/;
/plugin/;

/ {
	jetson-header-name = \"Jetson 40pin Header\";
	overlay-name = \"Trinetra relay pins\";
	compatible = $CLIST;

	fragment@0 {
		target = <&pinmux>;

		__overlay__ {
			pinctrl-names = \"default\";
			pinctrl-0 = <&jetson_io_pinmux>;

			jetson_io_pinmux: exp-header-pinmux {$NODES
			};
		};
	};
};"
echo "── overlay for pins ${TODO[*]}:"; echo "$DTS"
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
printf '%s\n' "$DTS" > "$TMP/trinetra-relay-pins.dts"
dtc -q -O dtb -o "$TMP/trinetra-relay-pins.dtbo" "$TMP/trinetra-relay-pins.dts"
echo "── compiles: OK"
HDR=$(python3 "$JIO" -l 2>/dev/null | sed -n 's/^Header \([0-9]*\)[^:]*: Jetson 40pin Header.*/\1/p' | head -1)
HDR=${HDR:-1}
if [ "$APPLY" != 1 ]; then
  echo "── dry run: nothing changed. With --apply: /boot/trinetra-relay-pins.dtbo + \"$JIO -n $HDR='Trinetra relay pins'\", then reboot."
  exit 0
fi
[ -f /boot/trinetra-relay-pins.dtbo ] && cp -a /boot/trinetra-relay-pins.dtbo "/boot/trinetra-relay-pins.dtbo.$(date +%Y%m%d-%H%M%S).bak"
cp /boot/extlinux/extlinux.conf "/boot/extlinux/extlinux.conf.trinetra-$(date +%Y%m%d-%H%M%S).bak"
install -m 644 "$TMP/trinetra-relay-pins.dtbo" /boot/trinetra-relay-pins.dtbo
python3 "$JIO" -n "$HDR=Trinetra relay pins"
echo "── done. Reboot to finish (sudo reboot). Undo: set 'DEFAULT primary' in /boot/extlinux/extlinux.conf, reboot."
