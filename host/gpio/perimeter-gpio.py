#!/usr/bin/env python3
"""perimeter-gpio — relay outputs on the Jetson's 40-pin header for the perimeter alerts (runs on the HOST, as root).

The perimeter dashboard (in its container, no devices, no privileges) writes jobs into <data>/gpio/requests/*.json:
    set {pin, on}                      the team's ON / OFF switch (ON never lasts longer than HARD_MAX_S)
    test {pin, seconds}                Test: ON for 1-10 s
    alert {pins, seconds, until_off}   an alert: ON for `seconds` (until_off: until alert_off, at most `seconds`)
    alert_off {pins}                   the alert was acknowledged: the pins an alert switched on go OFF
    off_all                            every pin OFF
and <data>/gpio/config.json (written by the dashboard): the pins in use (label, use for alerts, relay HIGH / LOW) and
the team's "unlock" switch. This agent rewrites <data>/gpio/status.json every 5 s and after every change.

Safety: every pin in use is driven OFF on start and on stop; nothing stays ON past its time (HARD_MAX_S at most).
Pins are driven through the GPIO character device (the kernel's v1 line-handle ioctls, the ABI of the libgpiod 1.6
tools on JetPack 6); the lines stay requested all the time (JetPack 6.2 / R36.4 puts a released header pin back to its
special function). Only a job name, pin numbers from the known list and small numbers are taken from a request; no
shell, standard library only.

JetPack 6 pinmux: the header pins come up as GPIO inputs with the output driver off (tristate). This agent only READS
the pad state (debugfs pinconf-groups) and reports "needs pinmux"; the team then either runs gpio-pinmux.sh (overlay,
reboot — persistent) or switches on "unlock" (config.json): the agent clears the tristate bit of the chosen pins'
PADCTL registers at run time (lost at every boot; put back when the agent stops). Research: ~/Trinetra/plans/GPIO_RELAY_PLAN.md

GPIO_FAKE=1: no hardware (laptop tests) — pin levels go to <data>/gpio/fake_pins.json; GPIO_FAKE_NEEDS="7,29" makes
those pins report "needs pinmux".
"""
import fcntl
import json
import mmap
import os
import re
import signal
import struct
import sys
import tempfile
import time
from pathlib import Path

DATA = Path(os.environ.get("PERIMETER_DATA", "/home/nvidia/PERIMETER_data"))
DIR = DATA / "gpio"
REQ, STATUS, CONFIG = DIR / "requests", DIR / "status.json", DIR / "config.json"
FAKE = os.environ.get("GPIO_FAKE") == "1"
RUN = Path(os.environ.get("GPIO_RUN_DIR") or (DIR / "fake_run" if FAKE else "/run/perimeter-gpio"))   # PADCTL to put back
FAKE_FILE = DIR / "fake_pins.json"
VERSION = 1
HARD_MAX_S = 1800                                    # 30 min: no pin stays ON longer, whatever asked for it
CHIP_LABEL = "tegra234-gpio"
PINCONF = Path("/sys/kernel/debug/pinctrl/2430000.pinmux/pinconf-groups")
# Orin Nano / NX dev kit (P3768) 40-pin header: physical pin → (line name, offset on tegra234-gpio, pinctrl group,
# PADCTL register). Source: NVIDIA Jetson.GPIO JETSON_ORIN_NX_PIN_DEFS; names / offsets / groups checked on the site
# Jetson (gpioinfo, pinconf-groups), 5 Dec 2026.
PINS = {
    7: ("PAC.06", 144, "soc_gpio59_pac6", 0x2448030), 11: ("PR.04", 112, "uart1_rts_pr4", 0x2430098),
    12: ("PH.07", 50, "soc_gpio41_ph7", 0x2434088), 13: ("PY.00", 122, "spi3_sck_py0", 0x243D030),
    15: ("PN.01", 85, "soc_gpio39_pn1", 0x2440020), 16: ("PY.04", 126, "spi3_cs1_py4", 0x243D020),
    18: ("PY.03", 125, "spi3_cs0_py3", 0x243D010), 19: ("PZ.05", 135, "spi1_mosi_pz5", 0x243D040),
    21: ("PZ.04", 134, "spi1_miso_pz4", 0x243D018), 22: ("PY.01", 123, "spi3_miso_py1", 0x243D000),
    23: ("PZ.03", 133, "spi1_sck_pz3", 0x243D028), 24: ("PZ.06", 136, "spi1_cs0_pz6", 0x243D008),
    26: ("PZ.07", 137, "spi1_cs1_pz7", 0x243D038), 29: ("PQ.05", 105, "soc_gpio32_pq5", 0x2430068),
    31: ("PQ.06", 106, "soc_gpio33_pq6", 0x2430070), 32: ("PG.06", 41, "soc_gpio19_pg6", 0x2434080),
    33: ("PH.00", 43, "soc_gpio21_ph0", 0x2434040), 35: ("PI.02", 53, "soc_gpio44_pi2", 0x24340A0),
    36: ("PR.05", 113, "uart1_cts_pr5", 0x2430090), 37: ("PY.02", 124, "spi3_mosi_py2", 0x243D048),
    38: ("PI.01", 52, "soc_gpio43_pi1", 0x2434098), 40: ("PI.00", 51, "soc_gpio42_pi0", 0x2434090),
}
TRISTATE, E_INPUT, SFSEL = 1 << 4, 1 << 6, 1 << 10   # PADCTL bits (NVIDIA r36.4 adaptation guide; Jetson.GPIO gpio_cdev.py)

# GPIO character device, v1 ABI (linux/gpio.h; numbers checked against the header with a C sizeof/print)
GPIO_GET_CHIPINFO = 0x8044B401          # struct gpiochip_info: name[32] label[32] u32 lines            (68 bytes)
GPIO_GET_LINEINFO = 0xC048B402          # struct gpioline_info: u32 offset, u32 flags, name[32], consumer[32] (72)
GPIO_GET_LINEHANDLE = 0xC16CB403        # struct gpiohandle_request                                      (364)
GPIOHANDLE_SET_VALUES = 0xC040B409      # struct gpiohandle_data: u8 values[64]
GPIOHANDLE_GET_VALUES = 0xC040B408
GPIOHANDLE_REQUEST_OUTPUT = 1 << 1
GPIOLINE_FLAG_KERNEL = 1 << 0           # the line is in use (kernel or another program)
REQ_FMT = "<64I I 64B 32s I i"

state = {"pins": {}, "job": None, "error": None, "last_alert": None, "cfg": {"pins": {}, "unlock": False},
         "cfg_mtime": None, "pinconf": {}, "pinconf_at": 0.0, "board": "", "board_compat": ""}


def log(*a):
    print("[gpio]", *a, flush=True)


def _cstr(b: bytes) -> str:
    return b.split(b"\0", 1)[0].decode(errors="replace")


# ── the GPIO chip ──────────────────────────────────────────────────────────────────────────────────────────────────
class Chip:
    """tegra234-gpio through /dev/gpiochipN: the header lines found by name"""
    kind = "chip"

    def __init__(self):
        self.fd, self.path, self.lines, self.error = None, None, {}, None
        for dev in sorted(Path("/dev").glob("gpiochip*")):
            try:
                fd = os.open(str(dev), os.O_RDWR | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                buf = bytearray(68)
                fcntl.ioctl(fd, GPIO_GET_CHIPINFO, buf, True)
                if _cstr(buf[32:64]) == CHIP_LABEL:
                    lines = {}
                    for off in range(struct.unpack_from("<I", buf, 64)[0]):
                        info = bytearray(struct.pack("<II32s32s", off, 0, b"", b""))
                        fcntl.ioctl(fd, GPIO_GET_LINEINFO, info, True)
                        _, flags, name, consumer = struct.unpack("<II32s32s", info)
                        lines[_cstr(name)] = (off, bool(flags & GPIOLINE_FLAG_KERNEL), _cstr(consumer))
                    self.fd, self.path, self.lines = fd, str(dev), lines
                    break
            except OSError:
                pass
            os.close(fd)
        if self.fd is None:
            self.error = f"no GPIO chip labelled {CHIP_LABEL} (not a Jetson Orin?)"

    def line(self, pin):
        """(offset, busy-by-someone-else, consumer) or None"""
        name, off, _, _ = PINS[pin]
        got = self.lines.get(name)
        return got if got and got[0] == off else None

    def request(self, pin, level) -> int:
        off = PINS[pin][1]
        buf = bytearray(struct.pack(REQ_FMT, off, *([0] * 63), GPIOHANDLE_REQUEST_OUTPUT, int(level), *([0] * 63),
                                    b"perimeter-gpio", 1, 0))
        fcntl.ioctl(self.fd, GPIO_GET_LINEHANDLE, buf, True)
        return struct.unpack_from("<i", buf, 360)[0]

    @staticmethod
    def set(handle, level):
        data = bytearray(64)
        data[0] = 1 if level else 0
        fcntl.ioctl(handle, GPIOHANDLE_SET_VALUES, data, True)

    @staticmethod
    def get(handle) -> int:
        data = bytearray(64)
        fcntl.ioctl(handle, GPIOHANDLE_GET_VALUES, data, True)
        return data[0]

    @staticmethod
    def release(handle):
        os.close(handle)


class FakeChip:
    """no hardware: the levels go to a file (laptop tests)"""
    kind = "fake"

    def __init__(self):
        self.path, self.error, self.levels = "fake", None, {}

    def line(self, pin):
        return (PINS[pin][1], False, "")

    def _save(self):
        _write_safe(FAKE_FILE, json.dumps({str(p): v for p, v in sorted(self.levels.items())}))

    def request(self, pin, level) -> int:
        self.levels[pin] = int(bool(level))
        self._save()
        return pin

    def set(self, handle, level):
        self.levels[handle] = int(bool(level))
        self._save()

    def get(self, handle) -> int:
        return self.levels.get(handle, 0)

    def release(self, handle):
        self.levels.pop(handle, None)
        self._save()


# ── pad state (read) + the optional run-time unlock (write) ────────────────────────────────────────────────────────
_fake_pads: dict = {}


def read_pinconf() -> dict:
    """{group: {"tristate": 0/1, "enable-input": .., "pull": .., "gpio-mode": ..}} of the header pins"""
    groups = {g for _, _, g, _ in PINS.values()}
    if FAKE:
        needs = {int(x) for x in re.findall(r"\d+", os.environ.get("GPIO_FAKE_NEEDS", ""))}
        out = {}
        for pin, (_, _, g, _) in PINS.items():
            out[g] = {"tristate": _fake_pads.get(g, 1 if pin in needs else 0), "enable-input": 1,
                      "pull": 2 if pin in (7, 24, 26, 29, 31) else 1, "gpio-mode": 0}
        return out
    try:
        text = PINCONF.read_text()
    except OSError:
        return {}
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^\d+ \((\w+)\):", line)
        if m:
            cur = m.group(1) if m.group(1) in groups else None
            if cur:
                out[cur] = {}
            continue
        m = re.match(r"^\t([\w-]+)=(\d+)", line)
        if cur and m:
            out[cur][m.group(1)] = int(m.group(2))
    return out


def pinconf(force=False) -> dict:
    if force or time.time() - state["pinconf_at"] > 30:
        state["pinconf"], state["pinconf_at"] = read_pinconf(), time.time()
    return state["pinconf"]


def pad_of(pin) -> dict:
    return pinconf().get(PINS[pin][2], {})


def unlock_allowed() -> tuple:
    """only on a Jetson Orin NX / Nano module (the PADCTL table is for it), with the debugfs check readable"""
    if FAKE:
        return True, ""
    if "nvidia,p3767" not in state["board_compat"]:
        return False, "only for a Jetson Orin Nano / NX (this board's pin registers are not known)"
    if not PINCONF.is_file():
        return False, "the pad state cannot be read (debugfs) — the unlock could not be checked"
    return True, ""


SAVED = RUN / "padctl.json"


def _saved() -> dict:
    try:
        v = json.loads(SAVED.read_text())
        return {int(k): int(x) for k, x in v.items()} if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_saved(d: dict):
    RUN.mkdir(parents=True, exist_ok=True)
    tmp = SAVED.with_name(".padctl.tmp")
    tmp.write_text(json.dumps({str(k): v for k, v in d.items()}))
    os.replace(tmp, SAVED)


def _reg(addr, value=None) -> int:
    """read (or write) one 32-bit PADCTL register through /dev/mem"""
    if FAKE:
        g = next(g for _, _, g, a in PINS.values() if a == addr)
        if value is not None:
            _fake_pads[g] = 1 if value & TRISTATE else 0
        return 0x5A if _fake_pads.get(g, read_pinconf()[g]["tristate"]) else 0x4A
    page, off = addr & ~(mmap.PAGESIZE - 1), addr & (mmap.PAGESIZE - 1)
    fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC | os.O_CLOEXEC)
    try:
        m = mmap.mmap(fd, mmap.PAGESIZE, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=page)
        try:
            words = memoryview(m).cast("I")                    # one aligned 32-bit access
            try:
                if value is not None:
                    words[off // 4] = value
                return words[off // 4]
            finally:
                words.release()
        finally:
            m.close()
    finally:
        os.close(fd)


def unlock(pin) -> str:
    """the pad's output driver on (tristate bit cleared); checked against the kernel's view, undone when it did not
    take. '' = done (or already unlocked)"""
    addr, group = PINS[pin][3], PINS[pin][2]
    if pad_of(pin).get("tristate") == 0:
        return ""
    v = _reg(addr)
    if v & SFSEL:
        return "the pin is set to its special function, not GPIO"
    if not v & TRISTATE:
        return ""
    saved = _saved()
    saved.setdefault(pin, v)
    _save_saved(saved)
    _reg(addr, v & ~TRISTATE)
    time.sleep(0.05)
    if pinconf(force=True).get(group, {}).get("tristate") != 0:
        _reg(addr, saved[pin])
        saved.pop(pin, None)
        _save_saved(saved)
        pinconf(force=True)
        return "the unlock did not take (put back)"
    log(f"pin {pin}: unlocked (PADCTL {addr:#x} {v:#x} → {v & ~TRISTATE:#x})")
    return ""


def relock(pin=None):
    """the PADCTL values as they were before an unlock (one pin, or all)"""
    saved = _saved()
    for p in ([pin] if pin is not None else list(saved)):
        if p in saved and p in PINS:
            try:
                _reg(PINS[p][3], saved[p])
                log(f"pin {p}: put back as it was (PADCTL {saved[p]:#x})")
            except OSError as e:
                log(f"pin {p}: not put back: {e!r}")
            saved.pop(p, None)
    _save_saved(saved)
    pinconf(force=True)


# ── the pins in use ────────────────────────────────────────────────────────────────────────────────────────────────
def read_config():
    try:
        s = CONFIG.stat()
        m = (s.st_mtime_ns, s.st_ino, s.st_size)     # os.replace = a new inode: no change missed in one clock tick
    except OSError:
        m = None
    if m == state["cfg_mtime"]:
        return False
    try:
        c = json.loads(CONFIG.read_text()) if m else {}
        c = c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return False                                     # half-written: next round
    pins = {}
    for k, v in (c.get("pins") or {}).items():
        if str(k).isdigit() and int(k) in PINS and isinstance(v, dict):
            pins[int(k)] = {"active_low": v.get("relay") == "low"}
    state["cfg"], state["cfg_mtime"] = {"pins": pins, "unlock": c.get("unlock") is True}, m
    return True


def level(p, on) -> int:
    return int(bool(on) != bool(p.get("active_low")))   # LOW-trigger relay: ON = 0 V


def drive(pin, on, why=None, until=None):
    p = state["pins"].get(pin)
    if not p or p.get("handle") is None:
        return
    try:
        CHIP.set(p["handle"], level(p, on))
        p.update(on=bool(on), why=why if on else None, until=until if on else None, error=None)
    except OSError as e:
        p["error"] = f"could not switch: {e.strerror or e}"
        log(f"pin {pin}: {p['error']}")


def sync_pins():
    """hold every pin in config.json (OFF at first), let go of the others (OFF first); unlock when switched on"""
    want = state["cfg"]["pins"]
    for pin in list(state["pins"]):
        if pin not in want:
            release(pin)
    for pin in want:
        p = state["pins"].get(pin)
        if p is None:
            p = state["pins"][pin] = {"handle": None, "on": False, "why": None, "until": None, "error": None,
                                      "active_low": want[pin]["active_low"]}
            line = CHIP.line(pin) if not CHIP.error else None
            if CHIP.error:
                p["error"] = CHIP.error
            elif not line:
                p["error"] = f"line {PINS[pin][0]} not found on {CHIP_LABEL}"
            elif line[1]:
                p["error"] = f"in use by {line[2] or 'another program'}"
            else:
                try:
                    p["handle"] = CHIP.request(pin, level(p, False))
                    log(f"pin {pin} ({PINS[pin][0]}): held, OFF")
                except OSError as e:
                    p["error"] = f"could not take the pin: {e.strerror or e}"
        elif p["active_low"] != want[pin]["active_low"]:
            p["active_low"] = want[pin]["active_low"]    # the relay type changed: the same state, the other level
            drive(pin, p["on"], p["why"], p["until"])
        if p["handle"] is not None:
            try:                                         # a refused /dev/mem must never stop the agent (relays + OFF)
                if state["cfg"]["unlock"] and unlock_allowed()[0]:
                    why = unlock(pin)
                    p["unlock_error"] = why or None
                elif not state["cfg"]["unlock"] and pin in _saved():
                    relock(pin)
                    p["unlock_error"] = None
            except Exception as e:
                p["unlock_error"] = f"unlock not possible: {getattr(e, 'strerror', None) or e}"
                log(f"pin {pin}: {p['unlock_error']}")


def release(pin):
    p = state["pins"].pop(pin, None)
    if p and p.get("handle") is not None:
        try:
            CHIP.set(p["handle"], level(p, False))      # its own relay type (it is gone from the settings)
        except OSError:
            pass
        relock(pin)
        try:
            CHIP.release(p["handle"])
        except OSError:
            pass
        log(f"pin {pin}: let go (OFF)")


def all_off(only_why=None, pins=None):
    for pin, p in state["pins"].items():
        if p["on"] and (only_why is None or p["why"] == only_why) and (pins is None or pin in pins):
            drive(pin, False)


def _pins(v) -> list:
    out = []
    for x in (v if isinstance(v, list) else [v])[:40]:
        try:
            x = int(x)
        except (TypeError, ValueError):
            continue
        if x in PINS and x not in out:
            out.append(x)
    return out


def _secs(v, lo, hi, default) -> float:
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


# ── jobs ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def take_jobs() -> list:
    if not REQ.is_dir():
        return []
    jobs = []
    for p in sorted(REQ.glob("*.json")):
        try:
            if p.stat().st_size < 4096:
                j = json.loads(p.read_text())
                if isinstance(j, dict):
                    jobs.append(j)
        except (OSError, ValueError):
            pass
        p.unlink(missing_ok=True)
    return jobs


def do(job):
    kind, now = job.get("job"), time.time()
    state["job"], state["error"] = kind, None
    if kind in ("set", "test", "alert") and read_config():
        sync_pins()                                      # a pin the dashboard just added
    if kind == "set":
        for pin in _pins(job.get("pin")):
            if pin not in state["pins"]:
                log(f"pin {pin}: not in use — ignored")
                continue
            drive(pin, bool(job.get("on")), "manual", now + HARD_MAX_S) if job.get("on") else drive(pin, False)
            log(f"pin {pin}: {'ON' if job.get('on') else 'OFF'} (by hand)")
    elif kind == "test":
        s = _secs(job.get("seconds"), 1, 10, 3)
        for pin in [p for p in _pins(job.get("pin")) if p in state["pins"]]:
            drive(pin, True, "test", now + s)
            log(f"pin {pin}: test {s:g} s")
    elif kind == "alert":
        s = _secs(job.get("seconds"), 1, HARD_MAX_S, 300)
        pins = [p for p in _pins(job.get("pins")) if p in state["pins"]]
        for pin in pins:
            p = state["pins"][pin]
            until = max(now + s, p["until"] or 0) if p["on"] else now + s
            drive(pin, True, "alert", min(until, now + HARD_MAX_S))
        state["last_alert"] = {"at": now, "pins": pins, "seconds": s, "until_off": bool(job.get("until_off")),
                               "alert_id": job.get("alert_id") if isinstance(job.get("alert_id"), int) else None}
        log(f"alert → pins {pins} ON for at most {s:g} s")
    elif kind == "alert_off":
        pins = _pins(job.get("pins")) or None
        all_off("alert", pins)
        log("alert acknowledged → alert pins OFF")
    elif kind == "off_all":
        all_off()
        log("every pin OFF")
    state["job"] = None


def expire() -> bool:
    now, changed = time.time(), False
    for pin, p in state["pins"].items():
        if p["on"] and p["until"] and now >= p["until"]:
            drive(pin, False)
            log(f"pin {pin}: time up → OFF")
            changed = True
    return changed


# ── status ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def write_status(stopped=False):
    conf, pins = pinconf(), {}
    for pin, (name, off, group, _) in PINS.items():
        pad = conf.get(group, {})
        tri = pad.get("tristate")
        p = state["pins"].get(pin)
        lvl = None
        if p and p.get("handle") is not None:
            try:
                lvl = CHIP.get(p["handle"])
            except OSError:
                pass
        pins[str(pin)] = {
            "line": name, "offset": off, "used": p is not None,
            "pinmux": "ok" if tri == 0 else "needs" if tri == 1 else "unknown",
            "rest": {2: "high", 1: "low", 0: "floats"}.get(pad.get("pull")),
            "on": bool(p and p["on"]), "why": p and p["why"], "until": p and p["until"], "level": lvl,
            "held": bool(p and p.get("handle") is not None), "unlocked": pin in _saved(),
            "error": (p and (p.get("error") or p.get("unlock_error"))) or None}
    ok, why_not = unlock_allowed()
    st = {"updated": time.time(), "version": VERSION, "backend": CHIP.kind, "chip": CHIP.path,
          "chip_error": CHIP.error, "board": state["board"], "pinconf_readable": bool(conf),
          "unlock": state["cfg"].get("unlock", False), "unlock_allowed": ok, "unlock_why_not": why_not,
          "hard_max_s": HARD_MAX_S, "pins": pins, "last_alert": state["last_alert"], "job": state["job"],
          "error": state["error"], "stopped": stopped}
    _write_safe(STATUS, json.dumps(st))


def _write_safe(path: Path, text: str):
    """root writes into a folder the container can write: never through a planted symlink (O_EXCL temp file, the
    folder itself must not be a link)"""
    DIR.mkdir(parents=True, exist_ok=True)
    if DIR.is_symlink():
        raise OSError(f"{DIR} is a symbolic link — not written")
    fd, tmp = tempfile.mkstemp(dir=str(DIR), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def shutdown():
    """every pin OFF, the pads as they were, the lines let go"""
    for pin in list(state["pins"]):
        release(pin)
    relock()
    try:
        write_status(stopped=True)
    except Exception:
        pass
    log("stopped: every pin OFF")


def _stop(signum, _frame):
    raise SystemExit(0)


def main():
    global CHIP
    try:
        state["board"] = Path("/proc/device-tree/model").read_text().strip("\0\n ")
        state["board_compat"] = Path("/proc/device-tree/compatible").read_bytes().replace(b"\0", b" ").decode()
    except OSError:
        state["board"], state["board_compat"] = ("fake board" if FAKE else ""), ""
    CHIP = FakeChip() if FAKE else Chip()
    if CHIP.error:
        log(CHIP.error)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    last = 0.0
    try:
        if _saved():
            relock()                                     # a crash left a pad unlocked: as it was, first
        REQ.mkdir(parents=True, exist_ok=True)
        read_config()
        sync_pins()
        for j in take_jobs():                            # jobs left from before the start: OFF only (never a stale ON)
            if j.get("job") in ("off_all", "alert_off") or (j.get("job") == "set" and not j.get("on")):
                do(j)
        log(f"running · data {DIR} · {CHIP.kind} {CHIP.path} · {len(state['pins'])} pin(s) in use, all OFF")
        while True:
            changed = False
            try:
                if read_config():
                    sync_pins()
                    changed = True
            except Exception as e:                       # never stop the agent over one bad round
                state["error"] = repr(e)[:200]
                log("settings not applied:", repr(e))
            jobs = take_jobs()
            for j in jobs:
                try:
                    do(j)
                except Exception as e:                   # one bad job never stops the agent
                    state["job"], state["error"] = None, repr(e)[:200]
                    log("job failed:", repr(e))
            changed = expire() or changed or bool(jobs)
            if changed or time.time() - last > 5:
                try:
                    write_status()
                except Exception as e:
                    log("status not written:", repr(e))
                last = time.time()
            time.sleep(0.2)
    finally:
        shutdown()


CHIP = None
if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "safe-off":
        # ExecStopPost (also after a crash): the kernel let go of the lines; put back any unlocked pad so the pin rests
        # at its boot level, not driven
        relock()
        print("[gpio] safe-off: pads as they were")
    else:
        main()
