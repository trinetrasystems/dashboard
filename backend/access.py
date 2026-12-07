"""Trinetra Perimeter — sign-in, accounts and Activity Logs (the Workplace Analytics access model).

Who signs in:
  · the Trinetra team  — the IDs in SUPPORT_USERNAME (comma-separated), all with SUPPORT_PASSWORD from the settings
                         file; sees everything incl. Settings, Admin Accounts and Activity Logs
  · admin accounts     — made by the Trinetra team (Admin Accounts page); the password is also kept sealed so the
                         team can look it up again; an admin sees every client page and manages users
  · users              — made by an admin (Users page) with the permissions the admin picks

Kept from the perimeter VAPT hardening (security.py): PBKDF2 hashes, the password policy, sign-in throttling,
server-side sessions (only a SHA-256 of the token is stored) with an idle timeout, deny by default.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

import config
import security

SESSION_COOKIE = "trn_session"

# (key, label, help) — what an admin can grant a user
PERMISSIONS = [
    ("live", "See alerts", "The Live page (today's alerts, with the pictures) and which alerts are on"),
    ("manage_alerts", "Acknowledge alerts", "Mark alerts as seen (acknowledged)"),
    ("alert_rules", "Change alert settings", "Switch alerts on / off and their times (Alerts page)"),
    ("logs", "Logs & Charts", "The alert log (every alert, with its picture) and the charts"),
    ("export", "Download logs", "Download the alert log as CSV (Logs & Charts page)"),
]   # (29 Nov 2026: the Visits and Whitelist pages were removed — their permissions with them)
# Trinetra-side switches (29 Nov 2026, the user): a team-only tool handed to the client. Off (default): the Trinetra team
# only. On: the client's admins have it, and users whom an admin gives its permission (same key). Settings → Client access.
FEATURES = [
    ("zones", "Perimeter zones", "Draw and change the perimeter line and the regions on the camera pictures"),
    ("landing", "Landing memory", "See, take and remove the landing memory's pictures, and update the memory"),
    ("liveview", "Live view", "Watch every camera with its zones and detection boxes"),
    ("health", "Jetson health", "Temperatures, memory, disk (and when it would be full), SSD wear"),
]
FEATURE_KEYS = [k for k, _, _ in FEATURES]
PERMISSION_KEYS = [k for k, _, _ in PERMISSIONS] + FEATURE_KEYS   # (a feature's permission is kept while it is off)
_FEAT = [None, set()]                                 # (mtime, the features switched on)


def features_file():
    import config
    return os.path.join(config.DATA_DIR, "features.json")


def features_on() -> set:
    """the switched-on features (data/features.json, read again when it changes)"""
    f = features_file()
    try:
        m = os.stat(f).st_mtime
    except OSError:
        _FEAT[0], _FEAT[1] = None, set()
        return set()
    if m != _FEAT[0]:
        try:
            on = json.load(open(f))
            _FEAT[1] = {k for k in FEATURE_KEYS if isinstance(on, dict) and on.get(k) is True}
        except (OSError, ValueError):
            _FEAT[1] = set()
        _FEAT[0] = m
    return set(_FEAT[1])


def set_features(changes: dict) -> set:
    on = features_on()
    for k, v in changes.items():
        if k not in FEATURE_KEYS or not isinstance(v, bool):
            raise ValueError(f"unknown switch: {k}")
        (on.add if v else on.discard)(k)
    f = features_file()
    tmp = f + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({k: k in on for k in FEATURE_KEYS}, fh)
    os.replace(tmp, f)
    _FEAT[0] = None
    return features_on()


def visible_permissions() -> list:
    """the permissions an admin can give: the base ones + the switched-on features'"""
    on = features_on()
    return PERMISSIONS + [f for f in FEATURES if f[0] in on]
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
RESERVED_IDS = {"admin", "support", "trinetra", "root", "system"}

# Every page and what it needs (None = public). Pages not listed are refused.
PAGE_NEED = {
    "/login.html": None,
    "/": ("live",), "/index.html": ("live",),
    "/logs.html": ("logs",),                        # (29 Nov 2026: for admins + users; Visits, Whitelist pages removed)
    "/users.html": "admin", "/alerts.html": ("live",),
    "/admins.html": "support", "/activity.html": "support", "/admin.html": "support", "/deepstream.html": "support",
    "/recordings.html": "support",
    "/gpio.html": "support",                        # (5 Dec 2026: GPIO / Relay — relay outputs on the 40-pin header)
    "/vehicles.html": ("live",),                    # (4 Dec 2026: vehicle counting — as the Live page)
    "/site.html": ("@zones", "@landing", "@liveview", "@health"),     # the switched-on team tools (Settings → Client access)
}
PAGE_LABELS = {"/alerts.html": "Alerts", "/": "Live", "/index.html": "Live", "/whitelist.html": "Whitelist", "/logs.html": "Logs & Charts",
               "/visits.html": "Visits", "/users.html": "Users", "/admins.html": "Admin Accounts",
               "/activity.html": "Activity Logs", "/admin.html": "Settings",
               "/deepstream.html": "DeepStream", "/recordings.html": "Recordings", "/site.html": "Site",
               "/vehicles.html": "Vehicles", "/gpio.html": "GPIO / Relay"}
# where a signed-in person lands: the first page they may open
PAGE_ORDER = ["/index.html", "/alerts.html", "/logs.html", "/site.html", "/users.html", "/admin.html"]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ════════════════════════════════════════════════════════════════════════════
# SCHEMA
# ════════════════════════════════════════════════════════════════════════════
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    name          TEXT    NOT NULL DEFAULT '',
    password_hash TEXT    NOT NULL,                -- security.hash_password (PBKDF2-SHA256)
    permissions   TEXT    NOT NULL DEFAULT '[]',   -- JSON list of PERMISSION_KEYS (admins: all)
    active        INTEGER NOT NULL DEFAULT 1,
    role          TEXT    NOT NULL DEFAULT 'user' CHECK (role IN ('user','admin')),
    created_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    created_by    TEXT,
    last_login    TEXT,
    password_enc  TEXT                             -- admin accounts: the password sealed for the Trinetra team
);
CREATE TABLE IF NOT EXISTS web_sessions (
    token_hash  TEXT    PRIMARY KEY,               -- SHA-256 of the cookie (the cookie itself is never stored)
    role        TEXT    NOT NULL,                  -- user | admin | support
    user_id     INTEGER REFERENCES users(id) ON DELETE CASCADE,
    username    TEXT    NOT NULL,
    created     TEXT    NOT NULL,
    expires     TEXT    NOT NULL,
    last_seen   TEXT    NOT NULL,
    ip          TEXT
);
CREATE INDEX IF NOT EXISTS idx_websess_user ON web_sessions(user_id);
CREATE TABLE IF NOT EXISTS activity_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT    NOT NULL,                  -- local time, ISO
    actor       TEXT    NOT NULL,                  -- user ID (a refused sign-in: the ID that was typed)
    actor_role  TEXT    NOT NULL,                  -- user | admin | support | anonymous | system
    category    TEXT    NOT NULL,                  -- sign-in | account | alerts | whitelist | settings | data | pages | reports | other
    action      TEXT    NOT NULL,
    target      TEXT,
    ip          TEXT,
    ok          INTEGER NOT NULL DEFAULT 1         -- 0 = refused
);
CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity_log(ts);
"""


class Access:
    def __init__(self, db: Callable[[], sqlite3.Connection], db_lock):
        self.db, self.lock = db, db_lock
        self.limiter = security.LoginLimiter()
        self._audit_n = 0
        self._page_seen: dict = {}
        self._cred_key: Optional[bytes] = None

    def init_schema(self, conn: sqlite3.Connection):
        conn.executescript(SCHEMA)

    # ─── team ───────────────────────────────────────────────────────────────
    @staticmethod
    def team_ids() -> list:
        return [u.strip() for u in config.SUPPORT_USERNAME.split(",") if u.strip()]

    def team_member(self, username: str) -> Optional[str]:
        return next((u for u in self.team_ids() if u.lower() == username.lower()), None)

    # ─── sealed admin passwords (HMAC-SHA256 keystream + tag; key file next to the database) ───────────────────
    def _key(self) -> bytes:
        if self._cred_key is None:
            f = Path(config.DATA_DIR) / ".cred_key"
            if not f.exists():
                f.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(secrets.token_bytes(32))
            self._cred_key = f.read_bytes()[:32]
        return self._cred_key

    @staticmethod
    def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
        return b"".join(hmac.new(key, b"enc" + nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
                        for i in range(n // 32 + 1))[:n]

    def seal(self, pw: str) -> str:
        key, nonce, data = self._key(), secrets.token_bytes(16), pw.encode()
        ct = bytes(a ^ b for a, b in zip(data, self._stream(key, nonce, len(data))))
        tag = hmac.new(key, b"mac" + nonce + ct, hashlib.sha256).digest()[:16]
        return "v1$" + base64.urlsafe_b64encode(nonce + ct + tag).decode()

    def unseal(self, tok: Optional[str]) -> Optional[str]:
        if not tok or not tok.startswith("v1$"):
            return None
        try:
            raw, key = base64.urlsafe_b64decode(tok[3:]), self._key()
            nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
            if not hmac.compare_digest(tag, hmac.new(key, b"mac" + nonce + ct, hashlib.sha256).digest()[:16]):
                return None
            return bytes(a ^ b for a, b in zip(ct, self._stream(key, nonce, len(ct)))).decode()
        except Exception:
            return None

    _PW_CHARS = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/l/I

    @classmethod
    def generate_password(cls) -> str:
        """e.g. 'k7Rm2-xQp9W-4hTzc' (~87 bits)"""
        return "-".join("".join(secrets.choice(cls._PW_CHARS) for _ in range(5)) for _ in range(3))

    # ─── sessions ───────────────────────────────────────────────────────────
    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def session_hours(self, role: str) -> int:
        return config.ADMIN_SESSION_HOURS if role == "admin" else config.SESSION_HOURS

    def create_session(self, role: str, user_id: Optional[int], username: str, ip: str) -> tuple:
        token, now = secrets.token_urlsafe(32), datetime.now()
        hours = self.session_hours(role)
        conn = self.db()
        try:
            with self.lock, conn:
                conn.execute("DELETE FROM web_sessions WHERE expires<?", (_now(),))
                conn.execute("INSERT INTO web_sessions(token_hash,role,user_id,username,created,expires,last_seen,ip) "
                             "VALUES(?,?,?,?,?,?,?,?)",
                             (self._hash(token), role, user_id, username, now.isoformat(timespec="seconds"),
                              (now + timedelta(hours=hours)).isoformat(timespec="seconds"),
                              now.isoformat(timespec="seconds"), ip[:64]))
                if user_id:
                    conn.execute("UPDATE users SET last_login=? WHERE id=?", (now.isoformat(timespec="seconds"), user_id))
        finally:
            conn.close()
        return token, hours * 3600

    def delete_session(self, token: Optional[str]):
        if not token:
            return
        conn = self.db()
        try:
            with self.lock, conn:
                conn.execute("DELETE FROM web_sessions WHERE token_hash=?", (self._hash(token),))
        finally:
            conn.close()

    def delete_user_sessions(self, conn, user_id: int, keep_token: Optional[str] = None):
        conn.execute("DELETE FROM web_sessions WHERE user_id=? AND token_hash<>?",
                     (user_id, self._hash(keep_token) if keep_token else ""))

    def identity(self, token: Optional[str]) -> dict:
        """Who is calling. No / unknown / expired / idle cookie, or a disabled / deleted account = anonymous."""
        anon = {"role": "anonymous", "name": "", "username": "", "permissions": []}
        if not token:
            return anon
        h, now = self._hash(token), datetime.now()
        conn = self.db()
        try:
            s = conn.execute("SELECT * FROM web_sessions WHERE token_hash=?", (h,)).fetchone()
            if not s:
                return {**anon, "expired": True}
            # A session set by hand to run until 2099 or later is the site's wall screen (kiosk): it never goes
            # idle, so a power cut or network break of any length never leaves the screen on the sign-in page.
            # Every session made by signing in lasts 12 / 24 h and keeps the idle rule.
            kiosk = s["expires"] >= "2099"
            idle = not kiosk and now - datetime.fromisoformat(s["last_seen"]) > timedelta(minutes=config.IDLE_MINUTES)
            if now.isoformat() > s["expires"] or idle:
                with self.lock, conn:
                    conn.execute("DELETE FROM web_sessions WHERE token_hash=?", (h,))
                return {**anon, "expired": True}
            ident = None
            if s["role"] == "support" and self.team_member(s["username"]) and config.SUPPORT_PASSWORD:
                ident = {"role": "support", "name": "Trinetra team", "username": s["username"], "permissions": PERMISSION_KEYS}
            elif s["role"] in ("admin", "user"):
                u = conn.execute("SELECT * FROM users WHERE id=? AND active=1 AND role=?", (s["user_id"], s["role"])).fetchone()
                if u:
                    perms = PERMISSION_KEYS if u["role"] == "admin" else \
                        [p for p in json.loads(u["permissions"] or "[]") if p in PERMISSION_KEYS]
                    ident = {"role": u["role"], "name": u["name"] or u["username"], "username": u["username"],
                             "user_id": u["id"], "permissions": perms}
            if not ident:
                return {**anon, "expired": True}
            # last_seen at most once a minute: no database write on every poll
            if now - datetime.fromisoformat(s["last_seen"]) > timedelta(seconds=60):
                with self.lock, conn:
                    conn.execute("UPDATE web_sessions SET last_seen=? WHERE token_hash=?", (now.isoformat(timespec="seconds"), h))
            return ident
        finally:
            conn.close()

    # ─── who may open what ───────────────────────────────────────────────────
    @staticmethod
    def route_permission(method: str, path: str):
        """None = public · 'any' = signed in · a tuple of permission keys (any one of them) · 'admin' · 'support'.
        Deny by default: anything not listed needs the Trinetra team."""
        if path in PAGE_NEED:
            return PAGE_NEED[path]
        if path.startswith(("/css/", "/assets/", "/img/", "/fonts/")) or path in ("/favicon.ico", "/js/login.js", "/js/osk.js"):   # osk: kiosk keyboard, sign-in page too
            return None
        if path.startswith("/js/"):
            return "any"                                   # page scripts: signed in (no data in them)
        if path.endswith(".html"):
            return "support"
        if path in ("/api/login", "/api/logout", "/api/me"):
            return None
        if path.startswith("/images/"):
            return ("live", "logs")
        if path == "/ws":
            return ("live",)
        if not path.startswith("/api/"):
            return "support"
        if path == "/api/me/password":
            return "any"
        if path in ("/api/stats", "/api/perimeter/rules"):
            return "any"                                   # the top bar of every page
        if path.startswith("/api/users"):
            return "admin"
        # the team tools a switch hands to the client (29 Nov 2026) — checked before the team-only prefixes
        if path == "/api/site/features":
            return "any" if method == "GET" else "support"
        if path == "/api/site/cameras":
            return ("@zones", "@landing", "@liveview")
        if path == "/api/admin/health":
            return ("@health",)
        if re.fullmatch(r"/api/ds/(zones|frame)/[A-Za-z0-9-]{1,40}", path):
            return ("@zones",)
        if path == "/api/ds/landing" or path.startswith("/api/ds/landing/"):
            return ("@landing",)
        if path == "/api/captures" and method == "POST" or re.fullmatch(r"/api/captures/[A-Za-z0-9_-]{1,64}/stop", path):
            return ("@landing",)                           # (non-team: Normal-frames collections only — captures.py)
        if re.fullmatch(r"/api/ds/live/[A-Za-z0-9-]{1,40}", path):
            return ("@liveview",)
        if path.startswith(("/api/admins", "/api/audit", "/api/admin/")):
            return "support"
        if path == "/api/gpio" or path.startswith("/api/gpio/"):
            return "support"                               # GPIO / Relay: the Trinetra team only (never a feature switch)
        if path in ("/api/detections/export", "/api/vehicles/export", "/api/alerts/export"):
            return ("export",)
        if path in ("/api/vehicles/summary", "/api/vehicles/events"):
            return ("live",) if method == "GET" else "support"
        if path in ("/api/detections", "/api/detections/summary"):
            return ("logs",) if method == "GET" else "support"
        if path == "/api/alerts":                           # the alert log: Logs & Charts (6 Dec 2026)
            return ("live", "logs")
        if path in ("/api/sessions/active", "/api/alerts/recent", "/api/alerts/live", "/api/home") \
                or re.fullmatch(r"/api/cameras/[A-Za-z0-9-]{1,40}/picture", path):
            return ("live",)
        if path == "/api/alerts/ack-all" and method == "POST":
            return ("manage_alerts",)
        if path == "/api/alert-rules" or path.startswith("/api/alert-rules/"):
            if method == "GET":
                return ("live", "alert_rules")
            # new / deleted rules: the Trinetra team only; a change: the built-in alerts' on / off + time (app.py)
            return ("alert_rules",) if method == "PUT" else "support"
        if path == "/api/regions" or path.startswith("/api/regions/"):
            return ("alert_rules",)
        if path == "/api/speaker" or path.startswith("/api/speaker/"):
            return "support"                               # the Bluetooth speaker: Trinetra team only (6 Dec 2026)
        if re.fullmatch(r"/api/alerts/\d+/false-alarm", path) and method in ("POST", "DELETE"):
            return "admin"                                 # the client's admins + the Trinetra team (it teaches the detection)
        if re.fullmatch(r"/api/alerts/\d+/ack", path) and method == "POST":
            return ("manage_alerts",)
        if path == "/api/badges":                          # the class list: the Logs & Charts filters
            return ("logs",) if method == "GET" else "support"
        if path.startswith(("/api/badges/", "/api/sessions/")):
            return ("logs",) if method == "GET" else "support"
        return "support"

    @staticmethod
    def allowed(ident: dict, need) -> bool:
        role = ident["role"]
        if need is None or role == "support":
            return True
        if role == "anonymous" or need == "support":
            return False
        if isinstance(need, tuple) and any(p.startswith("@") for p in need):
            on = features_on()                        # a team tool: only while its switch is on
            keys = [p[1:] for p in need if p.startswith("@") and p[1:] in on]
            return bool(keys) and (role == "admin" or any(k in ident["permissions"] for k in keys))
        if role == "admin":
            return True
        if need == "admin":
            return False
        if need == "any":
            return True
        return any(p in ident["permissions"] for p in need)

    def first_page(self, ident: dict) -> Optional[str]:
        return next((p for p in PAGE_ORDER if self.allowed(ident, PAGE_NEED[p])), None)

    # ─── Activity Logs ───────────────────────────────────────────────────────
    def audit(self, actor: str, role: str, category: str, action: str, target: str = "", ip: str = "", ok: bool = True):
        """One row per sign-in, change, page opened or download. Never raises."""
        try:
            conn = self.db()
            try:
                with self.lock, conn:
                    conn.execute("INSERT INTO activity_log(ts,actor,actor_role,category,action,target,ip,ok) "
                                 "VALUES(?,?,?,?,?,?,?,?)",
                                 (_now(), (actor or "")[:64], role, category, action[:120], (target or "")[:200],
                                  (ip or "")[:64], int(ok)))
                    self._audit_n += 1
                    if self._audit_n % 500 == 1 and config.AUDIT_LOG_DAYS > 0:
                        conn.execute("DELETE FROM activity_log WHERE ts<?",
                                     ((datetime.now() - timedelta(days=config.AUDIT_LOG_DAYS)).isoformat(),))
            finally:
                conn.close()
        except Exception as e:
            print(f"[audit] not written: {e!r}")

    def page_opened(self, ident: dict, path: str) -> bool:
        """a page opened again by the same person within 10 minutes is one row"""
        k, now = (ident.get("username"), path), time.monotonic()
        if now - self._page_seen.get(k, -1e9) <= 600:
            return False
        if len(self._page_seen) > 5000:
            self._page_seen.clear()
        self._page_seen[k] = now
        return True

    def prune(self) -> int:
        if config.AUDIT_LOG_DAYS <= 0:
            return 0
        conn = self.db()
        try:
            with self.lock, conn:
                n = conn.execute("DELETE FROM activity_log WHERE ts<?",
                                 ((datetime.now() - timedelta(days=config.AUDIT_LOG_DAYS)).isoformat(),)).rowcount
        finally:
            conn.close()
        if n:
            print(f"[audit] removed {n} activity-log rows older than {config.AUDIT_LOG_DAYS} days")
        return n


# (method, path pattern, category, action); group 1 of the pattern = what it was done to (an id is resolved to a
# name before the change, so a deleted row is still named)
AUDIT_RULES = [(m, re.compile(p + "$"), c, a) for m, p, c, a in [
    ("POST", r"/api/users", "account", "Created user"), ("PUT", r"/api/users/(\d+)", "account", "Edited user"),
    ("DELETE", r"/api/users/(\d+)", "account", "Deleted user"),
    ("POST", r"/api/admins", "account", "Created admin account"), ("PUT", r"/api/admins/(\d+)", "account", "Edited admin account"),
    ("POST", r"/api/admins/(\d+)/reset-password", "account", "Set admin password"),
    ("DELETE", r"/api/admins/(\d+)", "account", "Deleted admin account"),
    ("POST", r"/api/alerts/(\d+)/ack", "alerts", "Acknowledged an alert"),
    ("DELETE", r"/api/admin/database/([^/]+/[^/]+)", "data", "Deleted a record"),
    ("DELETE", r"/api/admin/database/([^/]+)", "data", "Cleared a table"),
    ("POST", r"/api/admin/reset", "data", "Deleted all detection data"),
    ("POST", r"/api/ds/(start|stop|build)", "pipeline", "DeepStream"),
    ("POST", r"/api/alert-rules", "alerts", "Created an alert rule"),
    ("PUT", r"/api/alert-rules/(\d+)", "alerts", "Changed an alert rule"),
    ("DELETE", r"/api/alert-rules/(\d+)", "alerts", "Deleted an alert rule"),
    ("POST", r"/api/alerts/ack-all", "alerts", "Acknowledged all alerts"),
    ("POST", r"/api/alerts/(\d+)/false-alarm", "alerts", "Marked an alert as a false alarm"),
    ("DELETE", r"/api/alerts/(\d+)/false-alarm", "alerts", "Took back a false alarm"),
    ("PUT", r"/api/regions/([^/]+)/zone", "alerts", "Changed regions"),
    ("PUT", r"/api/speaker", "alerts", "Changed the speaker settings"),
    ("POST", r"/api/speaker/test", "alerts", "Test beep on the speaker"),
    ("POST", r"/api/speaker/connect", "alerts", "Connected a Bluetooth speaker"),
    ("POST", r"/api/speaker/forget", "alerts", "Removed the Bluetooth speaker"),
    ("PUT", r"/api/gpio", "settings", "Changed the relay (GPIO) alert settings"),
    ("PUT", r"/api/gpio/pins/(\d+)", "settings", "Changed a relay pin"),
    ("DELETE", r"/api/gpio/pins/(\d+)", "settings", "Stopped using a relay pin"),
    ("POST", r"/api/gpio/pins/(\d+)/switch", "settings", "Switched a relay pin"),
    ("POST", r"/api/gpio/pins/(\d+)/test", "settings", "Tested a relay pin"),
    ("POST", r"/api/gpio/test-alerts", "settings", "Tested the alert relay pins"),
    ("POST", r"/api/gpio/off-all", "settings", "Switched every relay pin OFF"),
    ("PUT", r"/api/ds/config", "pipeline", "Changed cameras / pipeline settings"),
    ("PUT", r"/api/ds/zones/([^/]+)", "pipeline", "Drew perimeter zones"),
    ("PUT", r"/api/site/features", "settings", "Changed client access (team tools for the client)"),
    ("POST", r"/api/ds/landing/build", "pipeline", "Built the landing memory"),
    ("POST", r"/api/ds/landing/take", "pipeline", "Took a normal frame by hand"),
    ("POST", r"/api/ds/landing/frames/remove", "pipeline", "Removed normal frames"),
    ("POST", r"/api/captures", "recordings", "Started a recording"),
    ("POST", r"/api/captures/([^/]+)/stop", "recordings", "Stopped a recording"),
    ("POST", r"/api/captures/([^/]+)/frames", "recordings", "Made frames of a recording"),
    ("POST", r"/api/captures/([^/]+)/pack", "recordings", "Compressed + zipped a recording"),
    ("POST", r"/api/captures/([^/]+)/send", "recordings", "Sent a recording to the laptop"),
    ("POST", r"/api/captures/([^/]+)/cancel-send", "recordings", "Cancelled sending a recording"),
    ("DELETE", r"/api/captures/([^/]+)", "recordings", "Deleted a recording"),
    ("POST", r"/api/captures/([^/]+)/marks", "recordings", "Logged a staged-test event"),
    ("DELETE", r"/api/captures/([^/]+/marks/\d+)", "recordings", "Removed a staged-test entry"),
    ("POST", r"/api/dongle/speedtest", "recordings", "Tested the 4G dongle speed"),
]]


def audit_rule(method: str, path: str):
    for m, rx, cat, act in AUDIT_RULES:
        if m == method:
            g = rx.fullmatch(path)
            if g:
                return cat, act, (g.group(1) if g.groups() else "")
    return None
