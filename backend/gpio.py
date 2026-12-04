"""Relay outputs on the Jetson's 40-pin header (GPIO / Relay page, Trinetra team only).

A relay module on a header pin switches a siren / buzzer / light. The dashboard runs in a container without devices;
the pins are driven by a host agent (host/gpio/perimeter-gpio.py, service perimeter-gpio, root). The two talk through
the data folder, as the Bluetooth speaker does:

    data/gpio/config.json        this module writes it: the pins in use (label, use for alerts, relay HIGH / LOW), the
                                 alert link (which alerts, how long) and the team's "unlock" switch
    data/gpio/requests/*.json    one file per job: set | test | alert | alert_off | off_all
    data/gpio/status.json        written by the agent every few seconds: per pin ON / OFF, pinmux ok / needs, errors
    data/gpio/active.json        the alerts that switched the alert pins on and are not acknowledged yet

Alerts: a new alert (Critical only by default, or All) switches the alert pins on — until someone acknowledges it (the
default; a safety limit, 5 min by default, 1-30) or for N seconds (5-300). Acknowledging the alert (Ack, Ack all, False
alarm) switches them off; gpio_loop (app.py) checks every 2 s. Nothing here may slow or break an alert: one small file
write, errors only logged. Without the agent (a laptop, a Jetson without the service) the page says so.
"""
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path

import config

DIR = Path(config.DATA_DIR) / "gpio"
CONFIG, STATUS, REQ, ACTIVE_FILE = DIR / "config.json", DIR / "status.json", DIR / "requests", DIR / "active.json"
AGENT_FRESH_S = 30
MAX_PENDING = 30
HARD_MAX_S = 1800                                     # the agent's own limit (no pin stays ON longer)
TEST_S = 3

# The Orin Nano / NX dev kit 40-pin header (JetPack 6). GPIO pins: physical → (line name, line offset on
# tegra234-gpio, what the pin is for besides GPIO). Source: NVIDIA Jetson.GPIO JETSON_ORIN_NX_PIN_DEFS; checked on the
# site Jetson (gpioinfo), 5 Dec 2026. "rest": the level the pin has while the Jetson starts (its pull: pinconf-groups),
# shown so the relay never clicks on during a restart.
PINS = {
    7: ("PAC.06", 144, "GPIO"), 11: ("PR.04", 112, "UART RTS"), 12: ("PH.07", 50, "I2S clock"),
    13: ("PY.00", 122, "SPI clock"), 15: ("PN.01", 85, "GPIO / PWM"), 16: ("PY.04", 126, "SPI CS1"),
    18: ("PY.03", 125, "SPI CS0"), 19: ("PZ.05", 135, "SPI MOSI"), 21: ("PZ.04", 134, "SPI MISO"),
    22: ("PY.01", 123, "SPI MISO"), 23: ("PZ.03", 133, "SPI clock"), 24: ("PZ.06", 136, "SPI CS0"),
    26: ("PZ.07", 137, "SPI CS1"), 29: ("PQ.05", 105, "GPIO"), 31: ("PQ.06", 106, "GPIO"),
    32: ("PG.06", 41, "GPIO / PWM"), 33: ("PH.00", 43, "GPIO"), 35: ("PI.02", 53, "I2S FS"),
    36: ("PR.05", 113, "UART CTS"), 37: ("PY.02", 124, "SPI MOSI"), 38: ("PI.01", 52, "I2S in"),
    40: ("PI.00", 51, "I2S out"),
}
BEST = (33, 32, 15, 29, 31, 7)                        # plain GPIO pins: the first choice for a relay
# every header position: (kind, text) — kind: gpio | 3v3 | 5v | gnd | i2c | uart
_FIXED = {1: ("3v3", "3.3 V"), 2: ("5v", "5 V"), 3: ("i2c", "I2C SDA"), 4: ("5v", "5 V"), 5: ("i2c", "I2C SCL"),
          8: ("uart", "UART TX"), 10: ("uart", "UART RX"), 17: ("3v3", "3.3 V"), 27: ("i2c", "I2C SDA"),
          28: ("i2c", "I2C SCL")}
GROUND = (6, 9, 14, 20, 25, 30, 34, 39)
HEADER = [{"n": n, "kind": "gpio" if n in PINS else "gnd" if n in GROUND else _FIXED[n][0],
           "text": PINS[n][0] if n in PINS else "Ground" if n in GROUND else _FIXED[n][1]} for n in range(1, 41)]

DEFAULTS = {"which": "critical", "mode": "ack", "ack_max_min": 5, "seconds": 30, "unlock": False, "pins": {}}
PIN_DEFAULTS = {"label": "", "alerts": False, "relay": "high"}
_lock = threading.RLock()                             # alert / Ack bookkeeping AND its job file: one order
_seq = [0]


def _write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _read(path: Path, default):
    try:
        v = json.loads(path.read_text())
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


# ── settings ───────────────────────────────────────────────────────────────────────────────────────────────────────
def load() -> dict:
    raw = _read(CONFIG, {})
    cfg = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS and k != "pins"}}
    pins = {}
    for k, v in (raw.get("pins") or {}).items() if isinstance(raw.get("pins"), dict) else []:
        if str(k).isdigit() and int(k) in PINS and isinstance(v, dict):
            pins[str(int(k))] = {**PIN_DEFAULTS, **{kk: vv for kk, vv in v.items() if kk in PIN_DEFAULTS}}
    cfg["pins"] = pins
    return cfg


def save(cfg: dict):
    _write(CONFIG, {k: cfg[k] for k in DEFAULTS})


def clean_pin(v) -> int:
    try:
        p = int(str(v).strip())
    except (TypeError, ValueError):
        raise ValueError("Pick a pin from the list")
    if p not in PINS:
        raise ValueError("That pin cannot switch a relay (power, ground, I2C and UART pins are not GPIO)")
    return p


def check_settings(raw: dict, cur: dict) -> dict:
    """the alert link + unlock, checked; raises ValueError"""
    out = dict(cur)
    if "which" in raw:
        if raw["which"] not in ("critical", "all"):
            raise ValueError("Switch on for: Critical alerts only, or All alerts")
        out["which"] = raw["which"]
    if "mode" in raw:
        if raw["mode"] not in ("ack", "seconds"):
            raise ValueError("Stay on: until Ack, or for some seconds")
        out["mode"] = raw["mode"]
    for key, lo, hi, what in (("ack_max_min", 1, 30, "Safety limit: 1 to 30 minutes"),
                              ("seconds", 5, 300, "Stay on: 5 to 300 seconds")):
        if key in raw:
            v = raw[key]
            if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                raise ValueError(what)
            try:
                n = int(float(v))
            except (TypeError, ValueError, OverflowError):
                raise ValueError(what)
            if not lo <= n <= hi or float(v) != n:
                raise ValueError(what)
            out[key] = n
    if "unlock" in raw:
        if not isinstance(raw["unlock"], bool):
            raise ValueError("Unlock: on or off")
        out["unlock"] = raw["unlock"]
    return out


_CTRL = re.compile(r"[\x00-\x1f\x7f<>]")


def check_pin(raw: dict, cur: dict) -> dict:
    """one pin's label / use for alerts / relay type, checked; raises ValueError"""
    out = {**PIN_DEFAULTS, **cur}
    if "label" in raw:
        if not isinstance(raw["label"], str):
            raise ValueError("Name: text")
        label = " ".join(_CTRL.sub("", raw["label"]).split())
        if len(label) > 40:
            raise ValueError("Name: at most 40 letters")
        out["label"] = label
    if "alerts" in raw:
        if not isinstance(raw["alerts"], bool):
            raise ValueError("Use for alerts: yes or no")
        out["alerts"] = raw["alerts"]
    if "relay" in raw:
        if raw["relay"] not in ("high", "low"):
            raise ValueError("Relay type: turns on with HIGH, or with LOW")
        out["relay"] = raw["relay"]
    return out


def alert_pins(cfg: dict) -> list:
    return sorted(int(p) for p, v in cfg["pins"].items() if v.get("alerts"))


def on_seconds(cfg: dict) -> int:
    """how long an alert keeps the pins on at most"""
    return min(HARD_MAX_S, cfg["ack_max_min"] * 60 if cfg["mode"] == "ack" else cfg["seconds"])


# ── the host agent ─────────────────────────────────────────────────────────────────────────────────────────────────
def status() -> dict:
    st = _read(STATUS, {})
    age = time.time() - float(st.get("updated", 0) or 0)
    st["agent"] = bool(st) and age < AGENT_FRESH_S and not st.get("stopped")
    st["agent_age_s"] = round(age) if st.get("updated") else None
    st["pending"] = len(list(REQ.glob("*.json"))) if REQ.is_dir() else 0
    return st


def request(job: str, **kw) -> bool:
    """one job for the host agent; False when too many wait already (agent down). Switching OFF always gets through."""
    if job not in ("set", "test", "alert", "alert_off", "off_all"):
        raise ValueError("unknown job")
    REQ.mkdir(parents=True, exist_ok=True)
    pending = sorted(REQ.glob("*.json"))
    if len(pending) >= MAX_PENDING:
        if job in ("set", "test") and kw.get("on", True):
            return False
        for p in pending[: len(pending) - MAX_PENDING + 1]:       # the newest counts, drop the oldest
            p.unlink(missing_ok=True)
    with _lock:                                       # the helper runs the jobs in file-name order: strictly rising
        _seq[0] += 1
        name = f"{time.time_ns():020d}-{_seq[0]:08d}-{secrets.token_hex(3)}.json"
        _write(REQ / name, {"job": job, "at": datetime.now().isoformat(timespec="seconds"), **kw})
    return True


# ── alerts ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def _active() -> dict:
    return {k: v for k, v in _read(ACTIVE_FILE, {}).items() if isinstance(v, dict)}


def wants(alert: dict, cfg: dict) -> bool:
    return bool(alert_pins(cfg)) and (cfg["which"] == "all" or alert.get("severity") == "critical")


def on_alert(alert: dict):
    """a new rule alert → the alert pins ON (when the team linked pins to this kind of alert)"""
    try:
        cfg = load()
        if not wants(alert, cfg):
            return
        pins, secs = alert_pins(cfg), on_seconds(cfg)
        aid = alert.get("alert_id")
        with _lock:                                   # open first, then ON: an Ack at the same moment sees this alert
            act = _active()
            act[str(aid if aid is not None else f"x{time.time_ns()}")] = {"until": time.time() + secs, "pins": pins}
            _write(ACTIVE_FILE, act)
            request("alert", pins=pins, seconds=secs, until_off=cfg["mode"] == "ack",
                    alert_id=aid if isinstance(aid, int) else None)
    except Exception as e:
        print(f"[gpio] alert → relay failed: {e!r}")


def on_ack(alert_ids=None):
    """alerts acknowledged (None = all): when no alert that switched the pins on is left open, the pins go OFF"""
    try:
        with _lock:
            act = _active()
            if not act:
                return False
            gone = list(act) if alert_ids is None else [str(a) for a in alert_ids if str(a) in act]
            if not gone:
                return False
            pins = sorted({p for k in gone for p in act[k].get("pins", [])})
            for k in gone:
                act.pop(k, None)
            _write(ACTIVE_FILE, act)
            if act:
                return False
            request("alert_off", pins=pins)
        return True
    except Exception as e:
        print(f"[gpio] ack → relay off failed: {e!r}")
        return False


def active_ids() -> list:
    """the open alerts (ids) that keep the pins on"""
    return [int(k) for k in _active() if k.isdigit()]


def tick(acknowledged_ids) -> bool:
    """every few seconds: the alerts acknowledged since (any way) or past their time are done; the last one done →
    the pins OFF. True when the pins were switched off."""
    try:
        with _lock:
            act = _active()
            if not act:
                return False
            now, done = time.time(), set(str(a) for a in acknowledged_ids or ())
            gone = [k for k, v in act.items() if k in done or float(v.get("until", 0)) <= now]
            if not gone:
                return False
            pins = sorted({p for k in gone for p in act[k].get("pins", [])})
            for k in gone:
                act.pop(k, None)
            _write(ACTIVE_FILE, act)
            if act:
                return False
            request("alert_off", pins=pins)
        return True
    except Exception as e:
        print(f"[gpio] relay check: {e!r}")
        return False
