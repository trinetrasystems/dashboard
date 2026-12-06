"""Trinetra Perimeter — alert rules (the Alerts page): what the client wants to be alerted about.

Every camera image the pipeline saves comes with a description of the frame (<image>.json: each object's kind —
person / object —, the named regions it stands in, whether it is in an alert region or outside the perimeter line, its
tracking id). Images without one (an edge device, a test image) are read from their file-name class. Each frame is
one OBSERVATION; the rules run on the observations:

  presence   anything matching in the region → an alert at once, once per presence (a presence ends after
             presence_gap seconds without a match)
  dwell      matching for `minutes` without a break longer than presence_gap → an alert, once per presence
  count      `count` or more matching objects in one frame → an alert (then not again within the cooldown)
  offline    a camera without frames for `minutes` (or the pipeline down while it should run) → an alert, once per outage

Gaps (intermittent tracking): a presence continues while matching objects are seen with breaks no longer than the
rule's `gap` seconds (default 60) — tracked 1–10 s, missed 11–20 s, tracked 21–25 s is ONE presence of 25 s; a new
tracking id, a pipeline restart or an object jittering on a region border does not split it either (presence is per
rule, camera and region, not per tracking id). One alert per presence (also when images arrive late or out of order);
`repeat` minutes re-alerts while the presence goes on (0 = once).
Offline: a camera that blinks back for a few seconds does not reset its outage — only 60 s of video in a row does.

Each rule: cameras ([] = all), region (*alert = a person on the perimeter line — climbing over the wall (29 Nov 2026;
before: any no-go area), *outside = outside the perimeter line, *any = any
region or outside, *near = any near-wall zone, *crossed = a person who crossed the perimeter line from outside to inside
(the pipeline's LineCrossing; such a frame is also an alert-region breach), *thrown = an object the pipeline's
throw detection saw thrown over the wall, in or out (alert kind "throw"), *thrower = such a throw with a person near the
wall / outside it just before, *landed = a thrown object the landing detection (PatchCore) then found on the ground
(alert kind "landing"), *unattended = a new object left in a landing zone for the set time, people around or not (kind "unattended"), or
one region's name), target (person / object / any), active days + hours (overnight allowed), cooldown, severity
(critical / warning), sound. (The whitelist is gone since 29 Nov 2026: nothing is exempt.)
Custom rules (no built-in key) are the Trinetra team's: the client's admins only switch the built-in alerts on / off and
set their times (app.py).

One throw, one alert (spec §7.6 "a later, stronger match upgrades an open alert"): the throw rules (*thrown, *thrower,
*landed) of a camera within FUSE_S of each other make ONE alert — the first one is stored, a stronger one (Critical
after Warning) upgrades it in place (severity, rule, message, picture; the dashboards and the speaker are told again),
an equal or weaker one adds nothing. Critical rules are looked at first for the same frame.
"""
import json
import re
import threading
from datetime import datetime, timedelta
from typing import Callable, Optional

RULE_TYPES = ("presence", "dwell", "count", "offline")
TARGETS = ("person", "object", "any")
SEVERITIES = ("critical", "warning")

# "False alarm" on an alert (client admins + the Trinetra team): what the detection learns from it
# (PERIMETER_THROW_DETECTION_SPEC §7.8). The alert is written to data/feedback/feedback.jsonl; the detection workers
# read it (on_feedback): "bank" = the landing / left-object detection adds that picture patch to the normal-scene bank
# at once; "negatives" = the throw detection keeps the crops for the next training of its throw checker; "none" =
# kept for the false-alarm counts only (person rules: tune the region / times instead). An undo writes an "undo" line:
# the worker takes back what it added for that alert.
FEEDBACK_LEARN = {"landing": "bank", "unattended": "bank", "anomaly": "bank", "throw": "negatives"}
NO_FALSE_ALARM_KINDS = ("offline",)                 # a camera without video is a fact, not a detection
SPECIAL_REGIONS = {"*alert": "on the perimeter line", "*outside": "outside the perimeter line", "*any": "any region or outside",
                   "*near": "any near-wall zone", "*crossed": "crossed the perimeter line",
                   "*thrown": "thrown over the wall", "*thrower": "thrown over the wall, person near",
                   "*landed": "thrown over the wall and landed", "*unattended": "object left (unattended)",
                   "*parked": "vehicle parked (unattended)"}
THROW_FAMILY = ("*thrown", "*thrower", "*landed")
THROWN_PICTURE = re.compile(r"_thrown-object_\d{8}-\d{6}-\d{3}\.jpg$")        # the pipeline's throw picture (its name)
FUSE_S = 60                                          # seconds: throw alerts of one camera this close are one alert
NEW_THROW_S = 10                                     # (6 Dec 2026) …but a new THROW this long after the last alert (or
# thrown the other way), is
# a new alert: the user's recording 20261206-114552 — a second real throw 36 s after the first was folded into it and
# never shown. A landing still upgrades its throw within FUSE_S; a throw seen again within NEW_THROW_S adds nothing.
SEV_RANK = {"warning": 1, "critical": 2}
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
CLASS_META = {                                       # file-name class → observation (images without a description)
    "boundry-object": {"kind": "object", "alert": True, "outside": False},
    "outside-person": {"kind": "person", "alert": False, "outside": True},
    "outside-object": {"kind": "object", "alert": False, "outside": True},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS alert_rules (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1,
    type          TEXT    NOT NULL,                -- presence | dwell | count | offline
    cameras       TEXT    NOT NULL DEFAULT '[]',   -- JSON list; [] = every camera
    region        TEXT    NOT NULL DEFAULT '*alert',
    target        TEXT    NOT NULL DEFAULT 'any',
    minutes       REAL    NOT NULL DEFAULT 0,
    count         INTEGER NOT NULL DEFAULT 0,
    days          TEXT    NOT NULL DEFAULT '[0,1,2,3,4,5,6]',   -- Mon = 0
    start         TEXT    NOT NULL DEFAULT '',     -- HH:MM ('' = all day); start > end = overnight
    "end"         TEXT    NOT NULL DEFAULT '',
    cooldown      REAL    NOT NULL DEFAULT 0,      -- minutes
    gap           REAL    NOT NULL DEFAULT 60,     -- seconds unseen before a presence ends
    repeat        REAL    NOT NULL DEFAULT 0,      -- minutes: re-alert while the presence goes on (0 = once)
    severity      TEXT    NOT NULL DEFAULT 'warning',
    sound         INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at    TEXT,
    created_by    TEXT
);
CREATE TABLE IF NOT EXISTS observations (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    frame    TEXT    NOT NULL UNIQUE,              -- camera|time|seq: a frame saved as several images counts once
    camera   TEXT    NOT NULL,
    ts       TEXT    NOT NULL,                     -- local time, ISO
    image    TEXT,
    objects  TEXT    NOT NULL                      -- JSON list
);
CREATE INDEX IF NOT EXISTS idx_obs_cam_ts ON observations(camera, ts);
"""

# THROW_RULE (28 Nov 2026, plan step F): a throw the pipeline's throw detection found (an object marked "thrown")
# alone = Warning, as agreed in step 0 (with a landing / a person near = Critical: later, with PatchCore). An existing
# install gets it once (alert_rules_throw_seeded), and a client who deletes it keeps it deleted.
THROW_RULE = {"name": "Throw over the wall", "type": "presence", "region": "*thrown", "target": "any",
              "severity": "warning", "cooldown": 1}
# LANDING_RULES (28 Nov 2026, step E; the levels the user chose on 27 Nov): throw + person near the wall, throw + landing,
# an unattended object = Critical. Seeded once (alert_rules_landing_seeded), as THROW_RULE.
LANDING_RULES = [
    {"name": "Throw, person near the wall", "type": "presence", "region": "*thrower", "target": "any",
     "severity": "critical", "cooldown": 1},
    {"name": "Thrown object landed", "type": "presence", "region": "*landed", "target": "any",
     "severity": "critical", "cooldown": 1},
    {"name": "Unattended object", "type": "presence", "region": "*unattended", "target": "any",
     "severity": "critical", "cooldown": 1},
]
# The user's alert model (28 Nov 2026, changed 29 Nov): 4 MAIN alerts (critical: siren, flashing bar, speaker) and one
# MINOR (warning: listed only, no sound). A throw is alerted only with a person near the wall in the minute before it (the
# pipeline decides); its landing joins that one alert. "Unattended object" = two rules with ONE time: an object the
# detector sees in a near-wall region (dwell, *near) and a new object the landing memory finds in a landing zone
# (*unattended; the time goes to the landing worker: ds/landing/alert_times.json) — people around it or not.
# Loitering = a person in a near-wall region for the set time. Climbing = a person on the perimeter line — since 5 Dec
# 2026 the pipeline marks it only when the line runs through the person's legs / hips for 2 s (zones.ClimbHold), then at once.
PARKED_RULE = {"name": "Unattended vehicle", "type": "dwell", "region": "*parked", "target": "any", "minutes": 10,
               "severity": "critical"}
DEFAULT_RULES = [
    {"name": "Person threw something over the wall", "type": "presence", "region": "*thrower", "target": "any",
     "severity": "critical", "cooldown": 1},
    {"name": "Thrown object landed", "type": "presence", "region": "*landed", "target": "any",
     "severity": "critical", "cooldown": 1},
    {"name": "Unattended object", "type": "presence", "region": "*unattended", "target": "any",
     "severity": "critical", "cooldown": 0, "gap": 10},   # each left object is reported once by the landing worker:
                                                         # no quiet time, and two objects 10 s apart are two alerts
    {"name": "Unattended object", "type": "dwell", "region": "*near", "target": "object", "minutes": 1,
     "severity": "critical"},
    {"name": "Person loitering near the wall", "type": "dwell", "region": "*near", "target": "person", "minutes": 5,
     "severity": "critical"},
    PARKED_RULE,
    {"name": "Person climbing over the wall", "type": "presence", "region": "*alert", "target": "person",
     "severity": "critical", "cooldown": 1},
    {"name": "Camera offline", "type": "offline", "minutes": 5, "severity": "warning", "sound": False},
]
# (6 Dec 2026, the user) Unattended vehicle: the SAME vehicle standing in the same place for `minutes` on any camera (the
# pipeline times it — scene.ParkedVehicles, the time from ds/landing/alert_times.json — and sends one picture with the
# object marked "parked"); one alert per vehicle, "parked since HH:MM". Added once to an existing install (alert_rules_v4).
# the simple Alert settings page: which built-in alert a rule is (None = a custom rule, Trinetra team)
def rule_key(r) -> Optional[str]:
    reg, typ, tgt = r.get("region"), r.get("type"), r.get("target")
    if typ == "offline":
        return "offline"
    return {"*thrower": "throw", "*landed": "landed", "*unattended": "unattended", "*thrown": "throw_alone",
            "*parked": "parked"}.get(reg) or (
        "climb" if reg == "*alert" and typ == "presence" else
        "loiter" if reg in ("*near", "*outside") and typ == "dwell" and tgt == "person" else
        "unattended_near" if reg == "*near" and typ == "dwell" and tgt == "object" else
        "left_outside" if reg == "*outside" and typ == "dwell" and tgt == "object" else None)


# the 29 Nov 2026 model on an existing install, once (alert_rules_v3): loitering = near the wall, "Object left outside
# the wall" removed (an object near the wall is an unattended object now), the near-wall unattended rule added
V3 = {"loiter": {"name": "Person loitering near the wall", "region": "*near"},
      "unattended": {"cooldown": 0, "gap": 10}}


V2 = {   # key → what the one-time update sets on an existing install (names, levels, minutes of the user's model)
    "throw": {"name": "Person threw something over the wall", "severity": "critical", "sound": 1},
    "landed": {"name": "Thrown object landed", "severity": "critical", "sound": 1},
    "unattended": {"name": "Unattended object", "severity": "critical", "sound": 1, "cooldown": 0, "gap": 10},
    "loiter": {"name": "Person loitering outside the wall", "severity": "critical", "sound": 1, "minutes": 5},
    "climb": {"name": "Person climbing over the wall", "severity": "critical", "sound": 1, "target": "person"},
    "left_outside": {"name": "Object left outside the wall", "severity": "warning", "sound": 0},
    "offline": {"name": "Camera offline", "severity": "warning", "sound": 0},
    "throw_alone": {"enabled": 0},                   # a throw with no person: no alert any more
}


def migrate(conn):
    """alert_rules + observations; the alerts table also holds rule alerts (session optional, rule columns)"""
    conn.executescript(SCHEMA)
    info = conn.execute("PRAGMA table_info(alerts)").fetchall()
    cols = {r[1]: r for r in info}
    if cols and cols["session_id"][3]:               # session_id NOT NULL (first versions): rebuild the table
        print("[migrate] alerts: session_id optional (alert rules)")
        conn.executescript("""
            ALTER TABLE alerts RENAME TO alerts_old;
            CREATE TABLE alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER REFERENCES sessions(id), badge TEXT NOT NULL,
                triggered_at DATETIME NOT NULL, duration_seconds INTEGER, telegram_sent INTEGER DEFAULT 0,
                email_sent INTEGER DEFAULT 0, acknowledged INTEGER DEFAULT 0, acknowledged_at DATETIME,
                acknowledged_by TEXT, kind TEXT DEFAULT 'dwell', camera TEXT, zone TEXT, image TEXT);
            INSERT INTO alerts(id, session_id, badge, triggered_at, duration_seconds, telegram_sent, email_sent, acknowledged,
                               acknowledged_at, acknowledged_by, kind, camera, zone, image)
                SELECT id, session_id, badge, triggered_at, duration_seconds, telegram_sent, email_sent, acknowledged,
                       acknowledged_at, acknowledged_by, kind, camera, zone, image FROM alerts_old;
            DROP TABLE alerts_old;
            CREATE INDEX IF NOT EXISTS idx_alerts_open ON alerts(acknowledged, triggered_at DESC);
            CREATE INDEX IF NOT EXISTS idx_alerts_kind ON alerts(kind, triggered_at DESC);""")
        cols = {r[1]: r for r in conn.execute("PRAGMA table_info(alerts)").fetchall()}
    for col, typ in (("rule_id", "INTEGER"), ("rule_name", "TEXT"), ("severity", "TEXT"), ("message", "TEXT"),
                     ("presence_start", "TEXT"), ("object_count", "INTEGER"), ("sound", "INTEGER DEFAULT 1"),
                     ("verdict", "TEXT"), ("verdict_by", "TEXT"), ("verdict_at", "TEXT"), ("verdict_note", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE alerts ADD COLUMN {col} {typ}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_rule ON alerts(rule_id, camera, triggered_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(triggered_at)")       # history by date (worst case: 100k+)
    conn.execute("UPDATE alerts SET acknowledged=0 WHERE acknowledged IS NULL")           # open = acknowledged=0 (the index)
    rcols = {r[1] for r in conn.execute("PRAGMA table_info(alert_rules)")}
    for col, typ in (("gap", "REAL NOT NULL DEFAULT 60"), ("repeat", "REAL NOT NULL DEFAULT 0")):
        if col not in rcols:
            conn.execute(f"ALTER TABLE alert_rules ADD COLUMN {col} {typ}")
    if not conn.execute("SELECT 1 FROM alert_rules LIMIT 1").fetchone() and \
            not conn.execute("SELECT 1 FROM sqlite_master WHERE name='alert_rules_seeded'").fetchone():
        for r in DEFAULT_RULES:
            c = check({**r, "enabled": True})
            conn.execute(f"INSERT INTO alert_rules({', '.join(_q(k) for k in c)}) VALUES({', '.join('?' * len(c))})",
                         [json.dumps(v) if isinstance(v, list) else v for v in c.values()])
        conn.execute("CREATE TABLE alert_rules_seeded (x)")   # the defaults once: a client who deletes them keeps it so
        conn.execute("CREATE TABLE IF NOT EXISTS alert_rules_throw_seeded (x)")   # a new install has it already
        conn.execute("CREATE TABLE IF NOT EXISTS alert_rules_landing_seeded (x)")
        conn.execute("CREATE TABLE IF NOT EXISTS alert_rules_v2 (x)")
        conn.execute("CREATE TABLE IF NOT EXISTS alert_rules_v3 (x)")
        conn.execute("CREATE TABLE IF NOT EXISTS alert_rules_v4 (x)")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='alert_rules_throw_seeded'").fetchone():
        conn.execute("CREATE TABLE alert_rules_throw_seeded (x)")   # (the throw-alone rule is not used any more)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='alert_rules_landing_seeded'").fetchone():
        for r in LANDING_RULES:
            if not conn.execute("SELECT 1 FROM alert_rules WHERE region=? LIMIT 1", (r["region"],)).fetchone():
                c = check({**r, "enabled": True})
                conn.execute(f"INSERT INTO alert_rules({', '.join(_q(k) for k in c)}) VALUES({', '.join('?' * len(c))})",
                             [json.dumps(v) if isinstance(v, list) else v for v in c.values()])
                print(f"[migrate] alert rule added: {r['name']} ({r['severity']})")
        conn.execute("CREATE TABLE alert_rules_landing_seeded (x)")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='alert_rules_v2'").fetchone():
        seen = set()                                  # the built-in rules → the user's model, once (the first of each)
        for row in conn.execute("SELECT id, region, type, target FROM alert_rules ORDER BY id").fetchall():
            k = rule_key(dict(zip(("id", "region", "type", "target"), row)))
            if k in V2 and k not in seen:
                seen.add(k)
                sets = V2[k]
                conn.execute(f"UPDATE alert_rules SET {', '.join(_q(c) + '=?' for c in sets)} WHERE id=?", [*sets.values(), row[0]])
                print(f"[migrate] alert rule {row[0]} → {sets}")
        for r in DEFAULT_RULES:                       # one missing (deleted before): added
            if rule_key(r) not in seen:
                c = check({**r, "enabled": True})
                conn.execute(f"INSERT INTO alert_rules({', '.join(_q(k) for k in c)}) VALUES({', '.join('?' * len(c))})",
                             [json.dumps(v) if isinstance(v, list) else v for v in c.values()])
                print(f"[migrate] alert rule added: {r['name']}")
        conn.execute("CREATE TABLE alert_rules_v2 (x)")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='alert_rules_v3'").fetchone():
        keys = {}
        for row in conn.execute("SELECT id, region, type, target FROM alert_rules ORDER BY id").fetchall():
            keys.setdefault(rule_key(dict(zip(("id", "region", "type", "target"), row))), []).append(row[0])
        for k, sets in V3.items():
            for rid in keys.get(k, [])[:1]:
                conn.execute(f"UPDATE alert_rules SET {', '.join(_q(c) + '=?' for c in sets)} WHERE id=?", [*sets.values(), rid])
                print(f"[migrate] alert rule {rid} → {sets}")
        for rid in keys.get("left_outside", []):     # its alerts stay in the history (rule_name kept on each alert)
            conn.execute("DELETE FROM alert_rules WHERE id=?", (rid,))
            print(f"[migrate] alert rule {rid} (Object left outside the wall) removed: an unattended object now")
        if "unattended_near" not in keys:
            r = next(r for r in DEFAULT_RULES if rule_key(r) == "unattended_near")
            land = conn.execute("SELECT enabled FROM alert_rules WHERE region='*unattended' ORDER BY id LIMIT 1").fetchone()
            c = check({**r, "enabled": bool(land[0]) if land else True})
            conn.execute(f"INSERT INTO alert_rules({', '.join(_q(k) for k in c)}) VALUES({', '.join('?' * len(c))})",
                         [json.dumps(v) if isinstance(v, list) else v for v in c.values()])
            print("[migrate] alert rule added: Unattended object (near the wall)")
        conn.execute("CREATE TABLE alert_rules_v3 (x)")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='alert_rules_v4'").fetchone():
        if not conn.execute("SELECT 1 FROM alert_rules WHERE region='*parked' LIMIT 1").fetchone():
            c = check({**PARKED_RULE, "enabled": True})
            conn.execute(f"INSERT INTO alert_rules({', '.join(_q(k) for k in c)}) VALUES({', '.join('?' * len(c))})",
                         [json.dumps(v) if isinstance(v, list) else v for v in c.values()])
            print("[migrate] alert rule added: Unattended vehicle (10 min)")
        conn.execute("CREATE TABLE alert_rules_v4 (x)")


def _q(k):
    return '"end"' if k == "end" else k


# ─── rules ───────────────────────────────────────────────────────────────────
def check(body: dict, known_cameras: Optional[set] = None) -> dict:
    """a rule from the page, validated → the columns to store; raises ValueError with a message for the page"""
    if not isinstance(body, dict):
        raise ValueError("invalid rule")
    name = str(body.get("name", "")).strip()
    if not 1 <= len(name) <= 60 or any(ord(c) < 32 for c in name):
        raise ValueError("Name: 1–60 characters")
    typ = body.get("type")
    if typ not in RULE_TYPES:
        raise ValueError("Type: presence, dwell, count or offline")
    cams = body.get("cameras") or []
    if not isinstance(cams, list) or len(cams) > 64 or not all(isinstance(c, str) and re.fullmatch(r"[A-Za-z0-9-]{1,40}", c) for c in cams):
        raise ValueError("Cameras: a list of camera names (empty = every camera)")
    if known_cameras is not None and any(c not in known_cameras for c in cams):
        raise ValueError(f"Unknown camera: {', '.join(c for c in cams if c not in known_cameras)}")
    region = str(body.get("region") or "*alert").strip()
    if region not in SPECIAL_REGIONS and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}", region):
        raise ValueError("Region: a region name, any alert region, outside the line, any region, any near-wall zone, "
                         "crossed the line, thrown over the wall (with a person near / landed) or object left")
    target = body.get("target") or "any"
    if target not in TARGETS:
        raise ValueError("Who: person, object or any")
    try:
        minutes = round(float(body.get("minutes") or 0), 4)      # (seconds allowed: 5 s = 0.0833 min)
        count = int(body.get("count") or 0)
        cooldown = round(float(body.get("cooldown") or 0), 2)
        gap = round(float(body.get("gap") if body.get("gap") not in (None, "") else 60), 1)
        repeat = round(float(body.get("repeat") or 0), 2)
    except (TypeError, ValueError):
        raise ValueError("Minutes, count, cooldown, gap and repeat are numbers")
    if not 10 <= gap <= 3600:
        raise ValueError("Gone after: 10–3600 seconds unseen")
    if not 0 <= repeat <= 24 * 60:
        raise ValueError("Repeat: 0–1440 minutes (0 = once per presence)")
    if typ == "dwell" and not 5 / 60 - 1e-4 <= minutes <= 24 * 60:
        raise ValueError("Time: 5 seconds – 1440 minutes")
    if typ == "offline" and not 0.5 <= minutes <= 24 * 60:
        raise ValueError("Minutes: 0.5–1440")
    if typ == "count" and not 1 <= count <= 1000:
        raise ValueError("Count: 1–1000")
    if not 0 <= cooldown <= 24 * 60:
        raise ValueError("Cooldown: 0–1440 minutes")
    days = body.get("days", list(range(7)))
    if not isinstance(days, list) or not days or not all(isinstance(d, int) and 0 <= d <= 6 for d in days):
        raise ValueError("Days: at least one day")
    start, end = str(body.get("start") or "").strip(), str(body.get("end") or "").strip()
    if bool(start) != bool(end) or (start and not (TIME_RE.match(start) and TIME_RE.match(end))) or (start and start == end):
        raise ValueError("Active hours: both times HH:MM (different), or both empty for all day")
    sev = body.get("severity") or "warning"
    if sev not in SEVERITIES:
        raise ValueError("Severity: critical or warning")
    return {"name": name, "enabled": int(bool(body.get("enabled", True))), "type": typ, "cameras": sorted(set(cams)),
            "region": region if typ != "offline" else "", "target": target if typ != "offline" else "any",
            "minutes": minutes if typ in ("dwell", "offline") else 0, "count": count if typ == "count" else 0,
            "days": sorted(set(days)), "start": start, "end": end, "cooldown": cooldown, "severity": sev,
            "gap": gap if typ in ("presence", "dwell") else 60, "repeat": repeat if typ in ("presence", "dwell") else 0,
            "sound": int(bool(body.get("sound", True)))}


def row_out(r) -> dict:
    d = dict(r)
    d["cameras"], d["days"] = json.loads(d["cameras"] or "[]"), json.loads(d["days"] or "[]")
    d["enabled"], d["sound"] = bool(d["enabled"]), bool(d["sound"])
    d["region_label"] = SPECIAL_REGIONS.get(d["region"], d["region"])
    d["key"] = rule_key(d)
    return d


def active_at(rule: dict, t: datetime) -> bool:
    """inside the rule's days and hours (an overnight window belongs to the day it starts)"""
    if not rule["start"]:
        return t.weekday() in rule["days"]
    hm = t.strftime("%H:%M")
    if rule["start"] < rule["end"]:
        return t.weekday() in rule["days"] and rule["start"] <= hm < rule["end"]
    if hm >= rule["start"]:
        return t.weekday() in rule["days"]
    if hm < rule["end"]:
        return (t - timedelta(days=1)).weekday() in rule["days"]
    return False


def obj_class(obj: dict) -> str:
    """the file-name class of a described object (as pipeline/zones.py cls())"""
    if obj.get("alert"):
        return "Boundry-object"
    side = "outside" if obj.get("outside") else "zone"
    return f"{side}-{'person' if obj.get('kind') == 'person' else 'object'}"


def matches(rule: dict, obj: dict, whitelist: set) -> bool:
    if whitelist and ((obj.get("label") or "").lower() in whitelist or obj_class(obj).lower() in whitelist):
        return False                                  # whitelisted: by detector label or by class
    if rule["target"] != "any" and obj.get("kind") != rule["target"]:
        return False
    reg = rule["region"]
    if reg == "*alert":
        return bool(obj.get("alert"))
    if reg == "*outside":
        return bool(obj.get("outside"))
    if reg == "*any":
        return bool(obj.get("alert") or obj.get("outside") or obj.get("regions"))
    if reg == "*near":
        return bool(obj.get("near"))
    if reg == "*crossed":
        return bool(obj.get("crossed"))
    if reg == "*thrown":
        return bool(obj.get("thrown"))
    if reg == "*thrower":
        return bool(obj.get("thrown") and obj.get("thrower"))
    if reg == "*landed":
        return bool(obj.get("landed"))
    if reg == "*unattended":
        return bool(obj.get("unattended"))
    if reg == "*parked":
        return bool(obj.get("parked"))
    return reg.lower() in [n.lower() for n in obj.get("regions") or []]


def for_camera(rule: dict, camera: str) -> bool:
    return not rule["cameras"] or camera in rule["cameras"]


# ─── the engine ──────────────────────────────────────────────────────────────
class Engine:
    """thread-safe; `db` opens a connection, `lock` serialises writes (the app's), `notify(alert)` is called for each
    new alert (outside the lock), `gap()` = presence gap in seconds"""

    def __init__(self, db: Callable, lock, notify: Callable[[dict], None], gap: Callable[[], float]):
        self.db, self.lock, self.notify, self.gap = db, lock, notify, gap
        self.outage: dict = {}                       # (rule id, camera) → since (datetime) for offline rules
        self._mu = threading.Lock()
        self._pres: dict = {}                        # (rule id, camera) → (rule signature, start, end): the presence last found

    # observations ----------------------------------------------------------
    @staticmethod
    def from_class(badge: str) -> Optional[dict]:
        m = CLASS_META.get((badge or "").lower())
        return {**m, "label": badge, "regions": [], "track": None} if m else None

    def ingest(self, camera: str, ts_local: datetime, image: str, meta: Optional[dict], badge: str) -> list:
        """one saved image (+ its frame description) → the alerts it raises (already stored; notify() called)"""
        if meta and isinstance(meta.get("objects"), list):
            objs = [o for o in meta["objects"][:200] if isinstance(o, dict)]
            frame = str(meta.get("frame") or f"{camera}|{ts_local.isoformat()}|{image}")[:200]
        else:
            o = self.from_class(badge)
            if not o:
                return []
            objs, frame = [o], f"{camera}|{ts_local.isoformat()}|{image}"
        clean = [{"label": str(o.get("label", ""))[:40], "kind": "person" if o.get("kind") == "person" else "object",
                  "regions": [str(n)[:40] for n in (o.get("regions") or [])][:20], "alert": bool(o.get("alert")),
                  "outside": bool(o.get("outside")), "near": bool(o.get("near")), "crossed": bool(o.get("crossed")),
                  "thrown": bool(o.get("thrown")), "thrower": bool(o.get("thrower")), "landed": bool(o.get("landed")),
                  "unattended": bool(o.get("unattended")), "parked": bool(o.get("parked")),
                  "since": str(o["since"])[:19] if isinstance(o.get("since"), str) else None,
                  "where": o.get("where") if o.get("where") in ("near", "outside") else None,
                  "throw_dir": o.get("throw_dir") if o.get("throw_dir") in ("in", "out") else None,
                  "age_s": round(float(o["age_s"])) if isinstance(o.get("age_s"), (int, float)) else None,
                  "track": o.get("track") if isinstance(o.get("track"), int) else None}
                 for o in objs]
        fired = []
        with self._mu:
            conn = self.db()
            try:
                with self.lock, conn:
                    cur = conn.execute("INSERT OR IGNORE INTO observations(frame, camera, ts, image, objects) VALUES(?,?,?,?,?)",
                                       (frame, camera, ts_local.isoformat(timespec="milliseconds"), image, json.dumps(clean)))
                    if not cur.rowcount:
                        return []                    # the same frame, saved as another class's image: counted once
                    wl = set()                       # the whitelist is gone (29 Nov 2026): nothing is exempt
                    rules = [row_out(r) for r in conn.execute("SELECT * FROM alert_rules WHERE enabled=1 AND type!='offline'")]
                    rules.sort(key=lambda r: -SEV_RANK.get(r["severity"], 0))   # Critical first (one throw, one alert)
                    for rule in rules:
                        if not for_camera(rule, camera) or not active_at(rule, ts_local):
                            continue
                        hit = [o for o in clean if matches(rule, o, wl)]
                        if not hit:
                            continue
                        a = self._evaluate(conn, rule, camera, ts_local, image, hit, wl)
                        if a:
                            fired.append(a)
            finally:
                conn.close()
        for a in fired:
            self.notify(a)
        return fired

    def _presence(self, conn, rule, camera, ts_local, wl) -> tuple:
        """(start, end) of the presence this frame belongs to: the connected run of matching observations around it —
        backwards AND forwards — with no break longer than the rule's gap (frames can arrive late or out of order).

        Fast path (the usual case, frames in order): the presence last found for this rule + camera is kept; a frame
        inside it, or at most one gap after its end, belongs to it. Anything else (a late frame, a new presence, the
        rule or the whitelist changed) walks the observations outwards from the frame in chunks and stops at the first
        break longer than the gap — the work is the presence's length, never a fixed window of hours."""
        gap = timedelta(seconds=rule.get("gap") or self.gap())
        sig = (gap, rule["region"], rule["target"], frozenset(wl))
        key = (rule["id"], camera)
        c = self._pres.get(key)
        if c and c[0] == sig:
            s, e = c[1], c[2]
            if s <= ts_local <= e:
                return s, e
            if e < ts_local <= e + gap and not conn.execute(
                    "SELECT 1 FROM observations WHERE camera=? AND ts>? AND ts<=? LIMIT 1",
                    (camera, ts_local.isoformat(timespec="milliseconds"), (ts_local + gap).isoformat(timespec="milliseconds"))).fetchone():
                # in order: nothing stored after this frame yet (a frame that came early could join a later presence)
                self._pres[key] = (sig, s, ts_local)
                return s, ts_local
        s = self._walk(conn, rule, camera, ts_local, wl, gap, -1)
        e = self._walk(conn, rule, camera, ts_local, wl, gap, +1)
        if len(self._pres) > 5000:
            self._pres.clear()
        self._pres[key] = (sig, s, e)
        return s, e

    def _walk(self, conn, rule, camera, ts_local, wl, gap, way, chunk=400) -> datetime:
        """the farthest matching observation reachable from ts_local in one direction without a break > gap"""
        last, cur_ts, cur_id = ts_local, ts_local.isoformat(timespec="milliseconds"), (2 ** 62 if way < 0 else -1)
        sql = ("SELECT id, ts, objects FROM observations WHERE camera=? AND (ts<? OR (ts=? AND id<?)) ORDER BY ts DESC, id DESC LIMIT ?"
               if way < 0 else
               "SELECT id, ts, objects FROM observations WHERE camera=? AND (ts>? OR (ts=? AND id>?)) ORDER BY ts, id LIMIT ?")
        while True:
            rows = conn.execute(sql, (camera, cur_ts, cur_ts, cur_id, chunk)).fetchall()
            for r in rows:
                t = datetime.fromisoformat(r["ts"])
                if abs(t - last) > gap:
                    return last
                if any(matches(rule, o, wl) for o in json.loads(r["objects"])):
                    last = t
            if len(rows) < chunk:
                return last
            cur_ts, cur_id = rows[-1]["ts"], rows[-1]["id"]

    @staticmethod
    def _track_dwell(conn, rule, camera, ts_local, wl, tracks, start) -> float:
        """seconds the longest-staying of these tracked people (tracking ids) has matched the rule up to this frame —
        looked at back to minutes + 2 min at most (longer is long enough), never before the presence's start"""
        since = max(start, ts_local - timedelta(seconds=rule["minutes"] * 60 + 120))
        first = {}
        for r in conn.execute("SELECT ts, objects FROM observations WHERE camera=? AND ts>=? AND ts<=? ORDER BY ts",
                              (camera, since.isoformat(timespec="milliseconds"), ts_local.isoformat(timespec="milliseconds"))):
            for o in json.loads(r["objects"]):
                k = o.get("track")
                if k in tracks and k not in first and matches(rule, o, wl):
                    first[k] = datetime.fromisoformat(r["ts"])
        return max(((ts_local - t).total_seconds() for t in first.values()), default=0.0)

    def reset_cache(self):
        """observations deleted (data reset): forget the kept presences"""
        self._pres.clear()

    @staticmethod
    def _what(rule, hit) -> str:
        kinds = {o["kind"] for o in hit}
        return "Person" if kinds == {"person"} else ("Object" if kinds == {"object"} else "Person / object")

    def _evaluate(self, conn, rule, camera, ts_local, image, hit, wl) -> Optional[dict]:
        now_utc = datetime.utcnow()
        last = conn.execute("SELECT triggered_at, presence_start FROM alerts WHERE rule_id=? AND camera=? "
                            "ORDER BY id DESC LIMIT 1", (rule["id"], camera)).fetchone()
        each_throw = rule["region"] in ("*thrown", "*thrower")   # (6 Dec 2026) every throw is its own event: _fuse decides
        if last and rule["cooldown"] and not each_throw and \
                now_utc - datetime.fromisoformat(last["triggered_at"]) < timedelta(minutes=rule["cooldown"]):
            return None
        where = SPECIAL_REGIONS.get(rule["region"], rule["region"])
        if rule["type"] == "count":
            if len(hit) < rule["count"]:
                return None
            noun = "people" if {o["kind"] for o in hit} == {"person"} else "objects"
            return self._store(conn, rule, camera, image, hit, None, 0, f"{len(hit)} {noun} in {where} (limit {rule['count']})")
        if rule["region"] == "*parked":              # the pipeline timed it: one picture per standing vehicle
            return self._parked(conn, rule, camera, image, hit, ts_local)
        start, end = self._presence(conn, rule, camera, ts_local, wl)
        dur = (end - start).total_seconds()
        if rule["type"] == "dwell" and rule.get("target") == "person":
            tracks = {o["track"] for o in hit if o.get("track") is not None}
            if tracks:                                   # (5 Dec 2026, the user) the SAME person for the time, not anyone:
                dur = min(dur, self._track_dwell(conn, rule, camera, ts_local, wl, tracks, start))   # a busy lane is no loiterer
        if rule["type"] == "dwell" and dur < rule["minutes"] * 60:
            return None
        # this presence alerted already? (an alert whose presence started anywhere inside it — also when images came
        # late or out of order and the presence turned out to start earlier)
        prev = conn.execute("SELECT triggered_at, presence_start FROM alerts WHERE rule_id=? AND camera=? AND presence_start>=? "
                            "AND presence_start<=? ORDER BY id DESC LIMIT 1",
                            (rule["id"], camera, start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"))).fetchone()
        if prev and not each_throw:                      # (6 Dec 2026) throws < gap apart are still separate throws
            if not rule.get("repeat") or now_utc - datetime.fromisoformat(prev["triggered_at"]) < timedelta(minutes=rule["repeat"]):
                return None
        what = self._what(rule, hit)
        at = {"*outside": "outside the wall", "*near": "near the wall"}.get(rule["region"], f"in {where}")   # plain words
        if rule["region"] in THROW_FAMILY or rule["region"] == "*unattended":
            msg = self._throw_msg(rule, hit)
        elif rule["region"] == "*alert" and any(o.get("crossed") for o in hit):
            msg = f"{what} climbed over the wall (crossed the perimeter line)"
        elif rule["region"] == "*alert":
            msg = f"{what} on the perimeter line (climbing over the wall)"
        elif rule_key(rule) == "unattended_near":
            lab = next((o.get("label") for o in hit if o.get("label")), "")
            msg = f"Object{f' ({lab})' if lab and lab != 'object' else ''} left near the wall for {int(dur // 60)} min {int(dur % 60)} s"
        elif rule["type"] == "dwell":
            msg = f"{what} {at} for {int(dur // 60)} min {int(dur % 60)} s"
        else:
            msg = f"{what} {at}" + (f" — still there after {int(dur // 60)} min {int(dur % 60)} s" if prev else "")
        if rule["region"] in THROW_FAMILY or (rule["region"] == "*unattended" and self._throw_alert(conn, camera)):
            return self._fuse(conn, rule, camera, image, hit, start, int(dur), msg)   # one throw = one alert
        return self._store(conn, rule, camera, image, hit, start, int(dur), msg)

    def _parked(self, conn, rule, camera, image, hit, ts_local) -> Optional[dict]:
        """Unattended vehicle: the vehicle standing longest in this picture; not again for the same picture (sent twice).
        The pipeline reports each parked vehicle once (its tracker keeps "reported" over restarts), so two vehicles
        parked since the same minute on one camera are two alerts (6 Dec 2026: the "since" ±60 s check merged them)"""
        o = max(hit, key=lambda x: x.get("age_s") or 0)
        age = float(o.get("age_s") or 0)
        if age < rule["minutes"] * 60 - 5:          # the time was just made longer: the pipeline will send it again later
            return None
        try:
            since = datetime.fromisoformat(o["since"]) if o.get("since") else ts_local - timedelta(seconds=age)
        except ValueError:
            since = ts_local - timedelta(seconds=age)
        if conn.execute("SELECT 1 FROM alerts WHERE rule_id=? AND camera=? AND image=? LIMIT 1",
                        (rule["id"], camera, image)).fetchone():
            return None
        seen = self.__dict__.setdefault("_parked_seen", {})     # (camera, track, since) → when: the same vehicle again
        key = (camera, o.get("track"), since.isoformat(timespec="minutes"))
        if o.get("track") is not None and key in seen:
            return None
        seen[key] = ts_local
        if len(seen) > 2000:
            for k in sorted(seen, key=seen.get)[:1000]:
                del seen[k]
        lab = (o.get("label") or "vehicle").strip()
        noun = "Vehicle" if lab.lower() in ("vehicle", "object", "") else lab[:1].upper() + lab[1:]
        at = {"near": " near the wall", "outside": " outside the wall"}.get(o.get("where"), "")
        mins = int(age // 60)
        msg = f"{noun} parked{at} since {since.strftime('%H:%M')} ({mins} min) — unattended"
        return self._store(conn, rule, camera, image, [o], since, int(age), msg)

    @staticmethod
    def _throw_msg(rule, hit) -> str:
        o = hit[0]
        way = {"in": "in over the wall", "out": "out over the wall"}.get(o.get("throw_dir"), "over the wall")
        where = ", ".join(o.get("regions") or []) or "a landing zone"
        if rule["region"] == "*unattended":
            return f"Object left in {where}" + (f" for {o['age_s']} s" if o.get("age_s") else "")
        if rule["region"] == "*landed":
            return f"Object thrown {way} — landed in {where}"
        if rule["region"] == "*thrower":
            return f"Object thrown {way} — person near the wall"
        return f"Object thrown {way}"

    @staticmethod
    def _throw_alert(conn, camera) -> bool:
        since = (datetime.utcnow() - timedelta(seconds=FUSE_S)).isoformat()
        return bool(conn.execute("SELECT 1 FROM alerts WHERE camera=? AND kind IN ('throw', 'landing') AND triggered_at>=? "
                                 "AND rule_id IS NOT NULL LIMIT 1", (camera, since)).fetchone())

    def _fuse(self, conn, rule, camera, image, hit, start, dur, msg) -> Optional[dict]:
        """one throw, one alert: a throw alert of this camera within FUSE_S → upgraded when this rule is stronger,
        else nothing new; none → a new alert"""
        since = (datetime.utcnow() - timedelta(seconds=FUSE_S)).isoformat()
        prev = conn.execute("SELECT * FROM alerts WHERE camera=? AND kind IN ('throw', 'landing') AND triggered_at>=? "
                            "AND rule_id IS NOT NULL ORDER BY id DESC LIMIT 1", (camera, since)).fetchone()
        if not prev:
            return self._store(conn, rule, camera, image, hit, start, dur, msg)
        if rule["region"] in ("*thrown", "*thrower"):
            try:
                gap = (datetime.utcnow() - datetime.fromisoformat(prev["triggered_at"])).total_seconds()
            except (TypeError, ValueError):
                gap = 0
            way = lambda m: "out" if " out over" in (m or "") else "in" if " in over" in (m or "") else None
            turned = prev["kind"] == "throw" and None not in (way(msg), way(prev["message"])) and way(msg) != way(prev["message"])
            if gap >= NEW_THROW_S or turned:             # another throw (or one the other way), not the same one again
                return self._store(conn, rule, camera, image, hit, start, dur, msg)
        if SEV_RANK.get(rule["severity"], 0) <= SEV_RANK.get(prev["severity"], 0) and not (
                rule["region"] == "*landed" and prev["kind"] == "throw"):
            return None                                  # already alerted as strongly
        kind = "landing" if rule["region"] == "*landed" else "throw"
        sev = rule["severity"] if SEV_RANK.get(rule["severity"], 0) >= SEV_RANK.get(prev["severity"], 0) else prev["severity"]
        zone = ", ".join(sorted({n for o in hit for n in o["regions"]}))[:200] or prev["zone"]   # where it landed
        # 30 Nov 2026 (the user): the throw's own picture (the whole frame in colour, the object in the air ringed, its
        # arc) stays the alert's picture when it is upgraded to "landed"; the message says where it landed, the landing
        # picture is in the Detection Log, and a False alarm finds the landing by the throw (landing.py learn)
        image = prev["image"] if rule["region"] == "*landed" and THROWN_PICTURE.search(prev["image"] or "") else (image or prev["image"])
        conn.execute("UPDATE alerts SET severity=?, rule_id=?, rule_name=?, message=?, image=?, kind=?, sound=?, zone=?, "
                     "acknowledged=0, acknowledged_at=NULL, acknowledged_by=NULL WHERE id=?",
                     (sev, rule["id"], rule["name"], msg[:300], image, kind, int(rule["sound"]), zone, prev["id"]))
        return {"alert_id": prev["id"], "rule_id": rule["id"], "rule_name": rule["name"], "severity": sev, "kind": kind,
                "camera": camera, "zone": zone, "message": msg, "image": image,
                "badge": prev["badge"], "sound": bool(rule["sound"]), "count": len(hit), "duration_seconds": dur,
                "upgraded": True}

    def _store(self, conn, rule, camera, image, hit, start, dur, msg) -> dict:
        labels = sorted({o["label"] for o in hit if o["label"]})
        regions = sorted({n for o in hit for n in o["regions"]}) or ([SPECIAL_REGIONS[rule["region"]]] if rule["region"] in SPECIAL_REGIONS else [rule["region"]])
        kind = "throw" if rule["region"] in ("*thrown", "*thrower") else "landing" if rule["region"] == "*landed" else \
            "unattended" if rule["region"] == "*unattended" else "parked" if rule["region"] == "*parked" else \
            "breach" if rule["severity"] == "critical" and rule["type"] == "presence" else rule["type"]
        cur = conn.execute(
            "INSERT INTO alerts(session_id, badge, triggered_at, duration_seconds, kind, camera, zone, image, rule_id, "
            "rule_name, severity, message, presence_start, object_count, sound) VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (", ".join(labels) or rule["target"], datetime.utcnow().isoformat(), dur, kind, camera, ", ".join(regions)[:200],
             image, rule["id"], rule["name"], rule["severity"], msg[:300],
             start.isoformat(timespec="seconds") if start else None, len(hit), int(rule["sound"])))
        return {"alert_id": cur.lastrowid, "rule_id": rule["id"], "rule_name": rule["name"], "severity": rule["severity"],
                "kind": kind, "camera": camera, "zone": ", ".join(regions), "message": msg, "image": image,
                "badge": ", ".join(labels), "sound": bool(rule["sound"]), "count": len(hit), "duration_seconds": dur}

    # offline ------------------------------------------------------------------
    STABLE_S = 60                                   # video this long in a row ends an outage (a blinking camera does not)

    def check_offline(self, now: datetime, cameras: list, running: bool, wanted: bool, streams: dict) -> list:
        """cameras: the enabled cameras; streams: name → seconds since its last frame (None = none yet) of a running
        pipeline. A camera is offline when the pipeline should run but is down, or its stream sends nothing for 15 s.
        An outage ends only after STABLE_S of video in a row (state per rule and camera: since, fired, online_since)."""
        fired = []
        with self._mu:
            conn = self.db()
            try:
                rules = [row_out(r) for r in conn.execute("SELECT * FROM alert_rules WHERE enabled=1 AND type='offline'")]
                live = set()
                for rule in rules:
                    for cam in cameras:
                        if not for_camera(rule, cam):
                            continue
                        key = (rule["id"], cam)
                        live.add(key)
                        st = self.outage.get(key)
                        down = wanted and (not running or streams.get(cam) is None or streams[cam] > 15)
                        if not down:
                            if st:
                                st["online_since"] = st["online_since"] or now
                                if (now - st["online_since"]).total_seconds() >= self.STABLE_S:
                                    self.outage.pop(key, None)        # back for good: the next outage alerts again
                            continue
                        if not st:
                            lag = streams.get(cam) if running and streams.get(cam) else 0
                            st = self.outage[key] = {"since": now - timedelta(seconds=lag), "fired": False, "online_since": None}
                        st["online_since"] = None                     # down again: the blink did not end the outage
                        if st["fired"] or not active_at(rule, now):
                            continue
                        mins = (now - st["since"]).total_seconds() / 60
                        if mins < rule["minutes"]:
                            continue
                        why = "the pipeline is not running" if not running else "no video from the camera"
                        with self.lock, conn:
                            a = self._store(conn, rule, cam, None, [], st["since"], int(mins * 60),
                                            f"Camera {cam} offline for {int(mins)} min — {why}")
                        st["fired"] = True
                        fired.append(a)
                for key in [k for k in self.outage if k not in live]:
                    self.outage.pop(key, None)                # rule / camera removed
            finally:
                conn.close()
        for a in fired:
            self.notify(a)
        return fired
