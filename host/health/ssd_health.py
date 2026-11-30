#!/usr/bin/env python3
"""SSD health for the perimeter dashboard (Settings → Jetson health), on the Jetson HOST as root — read-only and light.

The system disk's health log: an NVMe drive is asked directly (the NVMe "Get Log Page: SMART / health" admin command
through the kernel's ioctl — no package needed, works offline); any other drive (a USB-SATA / USB-NVMe bridge) through
smartctl when it is installed. Writes <data>/ssd_health.json (atomically) and one line a day to
<data>/ssd_history.jsonl (the last 400 kept: GB written per day → life left). Run once a day and 5 min after boot by
perimeter-health.timer. The same file format as Workplace Analytics' ssd_health.sh (29 Nov 2026).
    ssd_health.py [DATA_DIR=/home/nvidia/PERIMETER_data]
"""
import ctypes
import fcntl
import glob
import json
import os
import re
import struct
import subprocess
import sys
import time

NVME_ADMIN = 0xC0484E41                 # _IOWR('N', 0x41, struct nvme_admin_cmd) — 72 bytes


def _admin(fd, opcode, nsid, cdw10, size):
    buf = ctypes.create_string_buffer(size)
    cmd = bytearray(struct.pack("<BBHIIIQQII6III", opcode, 0, 0, nsid, 0, 0, 0, ctypes.addressof(buf), 0, size,
                                cdw10, 0, 0, 0, 0, 0, 0, 0))
    fcntl.ioctl(fd, NVME_ADMIN, cmd)
    return buf.raw


def _u128(b, o):
    return int.from_bytes(b[o:o + 16], "little")


def _txt(b):
    return b.decode("ascii", "replace").strip(" \x00") or None


def nvme(ctrl):
    """/dev/nvme0 → the health fields (None when it cannot be asked)"""
    fd = os.open(ctrl, os.O_RDONLY)
    try:
        log = _admin(fd, 0x02, 0xFFFFFFFF, (127 << 16) | 0x02, 512)      # Get Log Page, SMART / health, 512 bytes
        try:
            idc = _admin(fd, 0x06, 0, 1, 4096)                          # Identify Controller: model, serial, size
        except OSError:
            idc = None
    finally:
        os.close(fd)
    unit = 512000 / 1e9                                                  # a "data unit" = 1000 x 512 bytes
    out = {"type": "nvme", "critical_warning": log[0],
           "temperature_c": (int.from_bytes(log[1:3], "little") - 273) or None,
           "available_spare": log[3], "available_spare_threshold": log[4], "percentage_used": log[5],
           "read_gb": round(_u128(log, 32) * unit, 2), "written_gb": round(_u128(log, 48) * unit, 2),
           "power_cycles": _u128(log, 112), "power_on_hours": _u128(log, 128), "unsafe_shutdowns": _u128(log, 144),
           "media_errors": _u128(log, 160), "error_log_entries": _u128(log, 176),
           "passed": not (log[0] & 0x1F)}                                 # no critical-warning bit set
    if idc:
        out.update(serial=_txt(idc[4:24]), model=_txt(idc[24:64]), firmware=_txt(idc[64:72]),
                   capacity_gb=round(_u128(idc, 280) / 1e9, 1) or None)
    return out


def smartctl(dev):
    """any other drive: smartctl's JSON (the bridge types USB enclosures need), when smartctl is installed"""
    for t in ("sntjmicron", "sntrealtek", "sntasmedia", "nvme", "sat", "auto"):
        try:
            r = subprocess.run(["smartctl", "-j", "-a", "-d", t, dev], capture_output=True, text=True, timeout=30)
            d = json.loads(r.stdout or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        h = d.get("nvme_smart_health_information_log")
        if h or d.get("ata_smart_attributes"):
            h = h or {}
            return {"type": t, "model": d.get("model_name"), "serial": d.get("serial_number"),
                    "firmware": d.get("firmware_version"),
                    "capacity_gb": round((d.get("user_capacity") or {}).get("bytes", 0) / 1e9, 1) or None,
                    "passed": (d.get("smart_status") or {}).get("passed"), "critical_warning": h.get("critical_warning"),
                    "temperature_c": h.get("temperature") or (d.get("temperature") or {}).get("current"),
                    "available_spare": h.get("available_spare"), "available_spare_threshold": h.get("available_spare_threshold"),
                    "percentage_used": h.get("percentage_used"),
                    "written_gb": round(h.get("data_units_written", 0) * 512000 / 1e9, 2) if h else None,
                    "read_gb": round(h.get("data_units_read", 0) * 512000 / 1e9, 2) if h else None,
                    "power_on_hours": h.get("power_on_hours") or (d.get("power_on_time") or {}).get("hours"),
                    "power_cycles": h.get("power_cycles") or d.get("power_cycle_count"),
                    "unsafe_shutdowns": h.get("unsafe_shutdowns"), "media_errors": h.get("media_errors"),
                    "error_log_entries": h.get("num_err_log_entries")}
    return None


def system_disk():
    """the disk / is on: (/dev/nvme0n1p1 → /dev/nvme0n1, /dev/nvme0), (/dev/sda1 → /dev/sda, None)"""
    src = subprocess.run(["findmnt", "-no", "SOURCE", "/"], capture_output=True, text=True).stdout.strip()
    name = os.path.basename(src)
    m = re.match(r"(nvme\d+)n\d+(p\d+)?$", name)
    if m:
        return f"/dev/{name[:-len(m.group(2))] if m.group(2) else name}", f"/dev/{m.group(1)}"
    parent = subprocess.run(["lsblk", "-no", "PKNAME", src], capture_output=True, text=True).stdout.strip().splitlines()
    return (f"/dev/{parent[0]}" if parent and parent[0] else src), None


def main():
    data = sys.argv[1] if len(sys.argv) > 1 else "/home/nvidia/PERIMETER_data"
    dev, ctrl = system_disk()
    h, err = None, None
    if ctrl:
        try:
            h = nvme(ctrl)
        except OSError as e:
            err = f"NVMe health log not readable: {e}"
    if h is None:
        h = smartctl(dev)
        if h is None and not err:
            err = "not an NVMe drive and smartctl is not installed (apt install smartmontools)"
    st = open(f"/sys/block/{os.path.basename(dev)}/stat").read().split() if os.path.exists(f"/sys/block/{os.path.basename(dev)}/stat") else []
    up = float(open("/proc/uptime").read().split()[0])
    try:
        resets = sum(1 for l in subprocess.run(["dmesg"], capture_output=True, text=True, timeout=20).stdout.splitlines()
                     if re.search(r"reset .*speed.*usb device", l, re.I))
    except (OSError, subprocess.TimeoutExpired):
        resets = 0
    out = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "device": dev, "ok": h is not None, "error": err,
           **(h or {}), "boot_written_gb": round(int(st[6]) * 512 / 1e9, 2) if len(st) > 6 else None,
           "uptime_h": round(up / 3600, 1), "usb_resets_since_boot": resets}
    os.makedirs(data, exist_ok=True)
    tmp = os.path.join(data, ".ssd_health.json.tmp")
    with open(tmp, "w") as f:
        json.dump(out, f)
    os.replace(tmp, os.path.join(data, "ssd_health.json"))
    hist = os.path.join(data, "ssd_history.jsonl")
    lines = open(hist).read().splitlines() if os.path.exists(hist) else []
    day = out["checked_at"][:10]
    lines = [l for l in lines if not l.startswith('{"day": "%s"' % day)]      # one line per day (the latest)
    lines.append(json.dumps({"day": day, "written_gb": out.get("written_gb"), "percentage_used": out.get("percentage_used"),
                             "power_on_hours": out.get("power_on_hours"), "unsafe_shutdowns": out.get("unsafe_shutdowns")}))
    with open(hist + ".tmp", "w") as f:
        f.write("\n".join(lines[-400:]) + "\n")
    os.replace(hist + ".tmp", hist)
    print(json.dumps(out))


if __name__ == "__main__":
    main()
