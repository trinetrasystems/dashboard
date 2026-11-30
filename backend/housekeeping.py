"""Trinetra Perimeter — disk housekeeping (the Workplace Analytics optimisations).

  · image retention  — camera images are kept TRINETRA_IMAGE_RETENTION_DAYS days (today counts as one; 0 = forever);
                       older days are deleted at night (01:00–05:59), the detections / alerts stay in the database
  · disk guard       — under TRINETRA_DISK_MIN_FREE_GB free, the OLDEST day of images goes first, one day at a time,
                       never today, at any hour
  · gentle deletion  — 1000 files, then a 0.2 s pause: a big delete never stalls the disk for the live dashboard
  · storage numbers  — images per day, the average day and the room left (Settings → Image retention)
  · database backup  — nightly SQLite online backup on this device (integrity checked, the last 7 kept)
"""
import json
import os
import re
import shutil
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

import config

_TS_RE = re.compile(r"_(\d{4})(\d{2})(\d{2})-\d{6}(?:-\d{3})?\.jpg$")


def image_day(p: Path) -> Optional[str]:
    """YYYY-MM-DD of a camera image: from its name (<camera>_<class>_<YYYYMMDD-HHMMSS>.jpg), else its file time"""
    m = _TS_RE.search(p.name)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    try:
        return date.fromtimestamp(p.stat().st_mtime).isoformat()
    except OSError:
        return None


def image_days() -> dict:
    """{YYYY-MM-DD: [image paths]} of the archive"""
    out: dict = {}
    arch = Path(config.ARCHIVE_DIR)
    if not arch.is_dir():
        return out
    with os.scandir(arch) as it:
        for e in it:
            if e.is_file() and e.name.lower().endswith(".jpg"):
                p = Path(e.path)
                d = image_day(p)
                if d:
                    out.setdefault(d, []).append(p)
    return out


def trickle_delete(paths: list) -> int:
    """delete files 1000 at a time with a short pause between: the disk stays responsive"""
    n = 0
    for i, p in enumerate(paths, 1):
        try:
            p.unlink()
            n += 1
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"[retention] {p.name}: {e!r}")
        if i % 1000 == 0:
            time.sleep(0.2)
    return n


def free_gb() -> float:
    """free space of the disk the images are on (the nearest folder that exists: the archive is made on first use)"""
    p = Path(config.ARCHIVE_DIR)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free / 1e9
    except OSError:
        return 1e9


def disk_low() -> bool:
    return free_gb() < config.DISK_MIN_FREE_GB


def deletion_window(now: Optional[datetime] = None) -> bool:
    """old days are removed at night only (no deletes while people use the dashboard) — or at once when the disk is low"""
    return 1 <= (now or datetime.now()).hour < 6 or disk_low()


def retention(now: Optional[datetime] = None) -> int:
    """delete the images of days older than the days kept; returns the files removed"""
    keep = config.IMAGE_RETENTION_DAYS
    if keep <= 0 or not deletion_window(now):
        return 0
    cut = ((now or datetime.now()).date() - timedelta(days=keep - 1)).isoformat()
    old = [(d, ps) for d, ps in image_days().items() if d < cut]
    n = sum(trickle_delete(ps) for _, ps in sorted(old))
    if n:
        print(f"[retention] removed {n} image(s) of {len(old)} day(s) before {cut}: images kept {keep} days")
    return n


def disk_guard(now: Optional[datetime] = None) -> int:
    """the disk nearly full: delete the OLDEST day of images first, one day at a time, until there is room again —
    never today. Only images: the database stays."""
    n, today = 0, (now or datetime.now()).date().isoformat()
    while disk_low():
        days = image_days()
        older = sorted(d for d in days if d < today)
        if not older:
            break
        n += trickle_delete(days[older[0]])
        print(f"[disk-guard] {free_gb():.1f} GB free (< {config.DISK_MIN_FREE_GB:g} GB): removed the images of {older[0]}")
    return n


_STORAGE = [-1e9, {}]


def storage_stats() -> dict:
    """what the images take, the average day, and the room left before the disk guard at that rate"""
    if time.monotonic() - _STORAGE[0] > 600:            # measured at most every 10 minutes
        per = {}
        for d, ps in image_days().items():
            s = 0
            for p in ps:
                try:
                    s += p.stat().st_size
                except OSError:
                    pass
            per[d] = s
        _STORAGE[0], _STORAGE[1] = time.monotonic(), per
    per, today = _STORAGE[1], date.today().isoformat()
    past = [v for d, v in per.items() if d < today and v > 0] or [v for v in per.values() if v > 0]
    avg = sum(past) / len(past) / 1e9 if past else 0.0
    free = free_gb()
    return {"images_gb": round(sum(per.values()) / 1e9, 3), "days": len(per),
            "oldest_day": min(per) if per else None, "avg_gb_day": round(avg, 3) if avg else None,
            "free_gb": round(free, 1), "min_free_gb": config.DISK_MIN_FREE_GB,
            "room_days": int(max(0.0, free - config.DISK_MIN_FREE_GB) / avg) if avg else None,
            "keep_days": config.IMAGE_RETENTION_DAYS}


def refresh_storage():
    _STORAGE[0] = -1e9


# ─── Jetson health (Settings, Trinetra team; 29 Nov 2026 — as Workplace Analytics' SSD Health) ─────────────────────
SSD_ASSUMED_TBW = 40.0           # a cautious endurance for a budget 128–256 GB NVMe when the drive gives no wear meter


def _disk_history() -> Path:
    return Path(config.DATA_DIR) / "disk_history.jsonl"


def record_disk(now: Optional[datetime] = None):
    """one line a day (the latest of the day wins): the disk's used GB — the trend for "disk full in N days"."""
    now = now or datetime.now()
    try:
        du = shutil.disk_usage(config.DATA_DIR)
    except OSError:
        return
    day, f = now.date().isoformat(), _disk_history()
    try:
        lines = f.read_text().splitlines() if f.exists() else []
    except OSError:
        lines = []
    lines = [l for l in lines if not l.startswith('{"day": "%s"' % day)]
    lines.append('{"day": "%s", "used_gb": %.2f, "total_gb": %.1f}' % (day, du.used / 1e9, du.total / 1e9))
    tmp = f.with_name(".disk_history.jsonl.tmp")
    try:
        tmp.write_text("\n".join(lines[-400:]) + "\n")
        os.replace(tmp, f)
    except OSError:
        pass


def _temps() -> dict:
    """the Jetson's sensors by name (°C): cpu, gpu, soc (hottest of soc0–2), tj (the hottest spot the fan follows)"""
    out = {}
    for z in Path("/sys/class/thermal").glob("thermal_zone*"):
        try:
            name = (z / "type").read_text().strip().replace("-thermal", "")
            t = int((z / "temp").read_text()) / 1000
        except Exception:                             # some Jetson zones cannot be read (cv0–2: EAGAIN, seen as a
            continue                                  # TypeError inside read_text on the Orin) — skipped, never a 500
        key = "soc" if name.startswith("soc") else name
        if -40 < t < 150:
            out[key] = max(out.get(key, -99), round(t, 1))
    return out


def ssd_health() -> dict:
    """the host's daily reading (host/health/ssd_health.py → ssd_health.json, ssd_history.jsonl) explained:
    status, why, GB written a day, life left (the drive's own wear meter, else its endurance at today's rate)"""
    f = Path(config.DATA_DIR) / "ssd_health.json"
    try:
        h = json.loads(f.read_text())
    except (OSError, ValueError):
        return {"available": False}
    if not h.get("ok"):
        return {"available": False, "error": h.get("error"), "checked_at": h.get("checked_at")}
    rows = []
    try:
        rows = [json.loads(l) for l in f.with_name("ssd_history.jsonl").read_text().splitlines() if l.strip()]
    except (OSError, ValueError):
        pass
    per_day, basis = None, None
    pts = [r for r in rows if r.get("written_gb") is not None][-31:]
    if len(pts) >= 2:
        days = (date.fromisoformat(pts[-1]["day"]) - date.fromisoformat(pts[0]["day"])).days
        if days >= 1:
            per_day, basis = (pts[-1]["written_gb"] - pts[0]["written_gb"]) / days, f"last {days} days"
    if per_day is None and h.get("boot_written_gb") is not None and (h.get("uptime_h") or 0) >= 6:
        per_day, basis = h["boot_written_gb"] / h["uptime_h"] * 24, f"since the last start ({h['uptime_h']:.0f} h)"
    rated = float(os.environ.get("SSD_RATED_TBW") or 0) or SSD_ASSUMED_TBW
    written, pct, poh = h.get("written_gb"), h.get("percentage_used"), h.get("power_on_hours")
    years_tbw = ((rated * 1000 - written) / per_day / 365) if per_day and written is not None and per_day > 0 else None
    years_wear = (poh / 24 / 365 * (100 - pct) / pct) if pct and pct >= 1 and poh else None
    status, why = "good", []
    if h.get("passed") is False or (h.get("critical_warning") or 0) != 0 or (pct is not None and pct >= 100):
        status = "replace"; why.append("the drive reports a critical problem or is worn out")
    else:
        if pct is not None and pct >= 80:
            status = "watch"; why.append(f"{pct}% of its life used")
        if h.get("available_spare") is not None and h.get("available_spare_threshold") is not None \
                and h["available_spare"] <= h["available_spare_threshold"] + 10:
            status = "watch"; why.append("spare blocks running low")
        if (h.get("media_errors") or 0) > 0:
            status = "watch"; why.append(f"{h['media_errors']} media errors")
        if (h.get("temperature_c") or 0) >= 70:
            status = "watch"; why.append(f"hot ({h['temperature_c']} °C)")
        if (h.get("usb_resets_since_boot") or 0) > 0:
            status = "watch"; why.append(f"{h['usb_resets_since_boot']} USB resets since the start")
    try:
        stale = (datetime.now() - datetime.fromisoformat(h["checked_at"])).total_seconds() > 2 * 86400
    except (KeyError, ValueError):
        stale = True
    return {"available": True, **h, "status": status, "why": why, "stale": stale,
            "per_day_gb": round(per_day, 2) if per_day is not None else None, "per_day_basis": basis,
            "rated_tbw": rated, "rated_assumed": not os.environ.get("SSD_RATED_TBW"),
            "life_years_tbw": round(years_tbw, 1) if years_tbw is not None else None,
            "life_years_wear": round(years_wear, 1) if years_wear is not None else None}


def health() -> dict:
    """Settings → Jetson health: temperatures, memory, the disk and when it would be full, the SSD"""
    mem = {}
    try:
        mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo") if ":" in l}
    except OSError:
        pass
    try:
        du = shutil.disk_usage(config.DATA_DIR)
        total, used, free = du.total / 1e9, du.used / 1e9, du.free / 1e9
    except OSError:
        total = used = free = 0.0
    st = storage_stats()
    # the disk's growth a day: the daily readings (up to 30 days), else the camera images of an average day
    rows = []
    try:
        rows = [json.loads(l) for l in _disk_history().read_text().splitlines() if l.strip()]
    except (OSError, ValueError):
        pass
    grow, basis = None, None
    pts = rows[-31:]
    if len(pts) >= 3:
        days = (date.fromisoformat(pts[-1]["day"]) - date.fromisoformat(pts[0]["day"])).days
        if days >= 2:
            grow, basis = max(0.0, (pts[-1]["used_gb"] - pts[0]["used_gb"]) / days), f"disk use over the last {days} days"
    if grow is None and st.get("avg_gb_day"):
        grow, basis = st["avg_gb_day"], "camera images of an average day"
    usable = max(0.0, free - config.DISK_MIN_FREE_GB)
    # with images kept N days the images stop growing once N days are stored: will the disk hold them?
    keep = config.IMAGE_RETENTION_DAYS
    need_more = max(0.0, (st.get("avg_gb_day") or 0) * keep - (st.get("images_gb") or 0)) if keep else None
    if free <= config.DISK_MIN_FREE_GB:
        full_days, full_text = 0, (f"now: under {config.DISK_MIN_FREE_GB:g} GB free — the disk guard deletes the oldest "
                                   "day of camera images to keep room (recordings / normal frames are not deleted)")
    elif not grow:
        full_days, full_text = None, "no growth measured yet"
    elif keep and need_more is not None and need_more <= usable and (basis or "").startswith("camera"):
        full_days, full_text = None, f"never at this rate: images are kept {keep} days (about {round((st.get('avg_gb_day') or 0) * keep, 1)} GB), then the oldest day goes"
    else:
        full_days = int(usable / grow) if grow > 0 else None
        full_text = ("—" if full_days is None else "within a day" if full_days < 1 else
                     f"in about {full_days} days at {grow:.1f} GB a day")
    return {"temps": _temps(), "mem_total_gb": round(mem.get("MemTotal", 0) / 1048576, 1),
            "mem_available_gb": round(mem.get("MemAvailable", 0) / 1048576, 2),
            "disk_total_gb": round(total, 1), "disk_used_gb": round(used, 1), "disk_free_gb": round(free, 1),
            "disk_min_free_gb": config.DISK_MIN_FREE_GB, "growth_gb_day": round(grow, 2) if grow else None,
            "growth_basis": basis, "full_days": full_days, "full_text": full_text, "storage": st, "ssd": ssd_health()}


# ─── nightly database backup (stays on this device) ───────────────────────────
def backup_dir() -> Path:
    return Path(config.DATA_DIR) / "backups"


def db_backup(db: Callable[[], sqlite3.Connection], now: Optional[datetime] = None) -> str:
    now = now or datetime.now()
    bdir = backup_dir()
    bdir.mkdir(parents=True, exist_ok=True)
    dst = bdir / f"perimeter_{now:%Y%m%d}.db"
    tmp = dst.with_suffix(".db.tmp")
    tmp.unlink(missing_ok=True)
    src, out = db(), sqlite3.connect(tmp)
    try:
        src.backup(out)                                  # consistent snapshot; writers are not blocked (WAL)
    finally:
        out.close()
        src.close()
    fd = os.open(tmp, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    chk = sqlite3.connect(tmp)
    try:
        ok = chk.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        chk.close()
    if ok != "ok":
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"backup failed its integrity check: {ok}")
    os.replace(tmp, dst)
    os.chmod(dst, 0o600)
    keep = max(1, config.BACKUP_KEEP)
    for old in sorted(bdir.glob("perimeter_*.db"))[:-keep]:
        old.unlink(missing_ok=True)
    print(f"[backup] {dst.name}: {dst.stat().st_size // 1024} KB, integrity ok (keeping the last {keep})")
    return str(dst)


def backup_due(now: datetime, last: Optional[date]) -> bool:
    at = config.BACKUP_AT.strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at):
        return False                                     # BACKUP_AT empty / invalid = off
    if now.strftime("%H:%M") < at or last == now.date():
        return False
    return not (backup_dir() / f"perimeter_{now:%Y%m%d}.db").exists()
