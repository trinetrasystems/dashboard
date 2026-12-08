#!/usr/bin/env python3
"""Perimeter DeepStream pipeline: people / objects at the perimeter → camera images in the dashboard's incoming/.

  python3 perimeter_pipeline.py --config <ds/run/config_run.json> --pgie <ds/run/pgie_run.txt>

config_run.json (written by ds_control.py from the DeepStream page):
  {"streams": [{"name", "type": "rtsp"|"file", "uri", "transport": "tcp"|"udp"}], "zones": {camera: zone},
   "labels": [...], "save_every_s": 5, "frame_skip": 2, "loop_files": true, "incoming": "/root/PERIMETER/data/incoming"}
Pipeline: N x nvurisrcbin → nvstreammux 1920x1080 → nvinfer (YOLO) → nvtracker → nvvideoconvert RGBA → probe → fakesink.
Per frame, every detection is placed in the camera's zones (zones.py): a person ON the perimeter line (the line runs
through the box) → Boundry-object (breach: climbing over the wall), outside the perimeter line → outside-person / outside-object, inside → nothing.
Climbing since 5 Dec 2026 (the user, gate camera false alarms): the line must run through the person's legs / hips
(zones.climb_pose) and the same tracked person must stay so for 2 s (zones.ClimbHold; config "climb_cfg" {"hold_s",
"gap_s"}) — walking past the line takes under a second. One whole frame per camera
and class at most every save_every_s seconds is written to incoming/ as <camera>_<class>_<YYYYMMDD-HHMMSS>.jpg (960x540,
boxes + zones drawn) — exactly what the dashboard ingests. Live view: every 2 s per camera a 960x540 frame (zones +
boxes) in /dev/shm/perimeter_snap/<camera>.jpg, and the same frame without drawings in <camera>.clean.jpg (zone drawing).
Throw / landing detection groundwork (PERIMETER_THROW_DETECTION_SPEC): a camera with "throw" on is decoded at every frame
(the frame skip does not apply: a thrown object is in the picture for only 5–15 frames); every camera has a day / night
mode (scene.py: colour saturation with hysteresis), in the state file and in every frame description; while a "normal
frames" recording runs (ds/run/sampling.json, from the Recordings page) one clean whole 1920x1080 frame per camera every
N s goes to that recording — never one with something detected in a landing zone (the PatchCore banks must hold only
normal scenes). Band / landing / near regions are drawn on the live view.
Throw over the wall (throw.py, spec §7.4): for a throw camera with a throw band + the perimeter line, every frame's band
(only that strip, grey) + the frame's person and vehicle boxes (their motion is never a throw; vehicles since 5 Dec
2026: the sliding gate / vehicles along it) goes to the camera's own worker thread through a short queue (the oldest dropped and counted
when the worker is behind: the pipeline never waits). A throw → ds/throws/events.jsonl + a review picture
ds/throws/<YYYYmmdd>/<camera>_<time>.jpg + a THROW log line; no client alert yet (the alert logic comes later). Days older
than the image retention are deleted. Person crossed the wall (zones.LineCrossing): a tracked person outside the line
for 3 frames, then inside for 3 → that frame's person is a breach ("crossed", region "Perimeter line").
Throws both ways (28 Nov 2026, the user's choice): a camera's "throw_dir" = both (default) / in / out; the alert says
"thrown in" or "thrown out". A throw is sent to the dashboard ONLY with a person near the wall (zones.near_wall: in a
near-wall region, or close to the perimeter line when none is drawn) AT the time of the throw: seen in a frame from
THROWER_WINDOW_S (1 s) before the streak starts to 1 s after it ends (the user, 5 Dec 2026: "the person should be there at the
time of the throw"; was 60 s before it, so any passer-by made leaves / a branch a critical throw) → alert rule *thrower (a main alert); a throw
with nobody near is only logged. Landing / left objects (landing.py, PatchCore, step E): a camera with
a landing zone hands the landing worker — its OWN process, started here once a memory exists (bank.py) and started
again if it ever stops — one picture about every LANDING_EVERY_S (the landing tiles' part at full size + the frame at
960x540 + the people / vehicles in it); the worker's state is shown per camera.
Vehicle counting (4 Dec 2026, the Vehicles tab): every tracked vehicle (zones.VEHICLE_LABELS) is followed over the
camera's counting lines (zones.VehicleCounter); a completed crossing → <camera>_vehicle-count_<time>.jpg (960x540: the
line, its In arrow, the vehicle ringed) + its .json {"type": "count", "line", "direction": in|out, …} in incoming/ —
the dashboard stores it in its own table (never a detection, never an alert). Vehicles are not perimeter objects.
Robustness (as the Workplace Analytics pipeline, site-proven): a camera without frames for 10 s is re-created on its own
(an unreachable RTSP camera is port-checked first, every 60 s), source errors never stop the pipeline, the zones file is
re-read when it changes, RAM guard 700 MB / temperature 85 °C / disk 5 GB, stall watchdog, clean stop on SIGTERM.
"""
import argparse, collections, json, os, re, signal, socket, sys, threading, time
from datetime import datetime
from urllib.parse import urlparse
import cv2, numpy as np
import gi
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst
import pyds

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zones as Z
from savepolicy import SavePolicy
from scene import ModeDetector, Parked, ParkedVehicles, Sampler, busy, glare_mask, near_glare, saturation
from throw import ThrowDetector, strong_throw
from bank import landing_layout
import gates as G

ROOT = os.environ.get("PERIMETER_ROOT", "/root/PERIMETER")
DATA = os.environ.get("TRINETRA_DATA", f"{ROOT}/data")
SHM = os.environ.get("PERIMETER_SHM", "/dev/shm")
STATE = f"{SHM}/perimeter_state.json"
SNAPS = f"{SHM}/perimeter_snap"
MUX_W, MUX_H = 1920, 1080
OUT_W, OUT_H = 960, 540
MIN_FREE_GB, MAX_TEMP_C, RAM_FLOOR_KB = 5.0, 85.0, 716_800
RECONNECT_S = 10
RETRY_S = int(os.environ.get("PERIMETER_RETRY_S", "60"))
# RTSP input buffer (ms). nvurisrcbin keeps drop-on-latency ON (its default): late packets are dropped, so the pipeline
# never falls behind real time. (7 Dec 2026: 1000 ms with drop-on-latency OFF was tried for 7 min — the pipeline could
# not decode the 2880x1616 road-side camera at every frame in real time and fell 3.5 MIN behind; back to this.)
# (7 Dec 2026, 15:00) 300 → 1000 ms: with NEWEST_FRAME the input never waits for the pipeline, so a bigger buffer cannot
# fall behind real time any more (the 3.5 min of 16e52f7 came from the pipeline holding the input, drop-on-latency off);
# with the Jetson's CPU full (load 6 on 6 cores) the RTSP threads ran late and 300 ms still threw data away 30–80 times
# a minute on both cameras.
RTSP_LATENCY_MS = int(os.environ.get("PERIMETER_RTSP_LATENCY_MS", "1000"))
# (7 Dec 2026, the user: gate-camera vehicle pictures blocky / smeared, throws missed) NEWEST FRAME: each camera's decoded
# pictures go through a small leaky queue (NEWEST_KEEP pictures) before the muxer. When the pipeline is slow for a moment
# (several pictures written at once as a bus passes) the queue drops WHOLE old pictures and the decoder never waits;
# before, the decoder waited, the RTSP jitterbuffer filled and threw away PACKETS ("drop-on-latency"): the next 1–2 s of
# pictures were broken until the next key frame. Throw frame numbers count the camera's frames (skips = real gaps).
NEWEST_FRAME = os.environ.get("PERIMETER_NEWEST_FRAME", "1") != "0"
NEWEST_KEEP = 1
RTP_STATS_S = 60                                       # log the RTP packets lost / late per camera every minute
HANG_S, EXIT_S, CLOSE_S, CLOSE_MAX = 60, 20, 60, 3   # watchdog(): main loop silent / shutdown / old connection closing
TRACKER = "/opt/nvidia/deepstream/deepstream/samples/configs/deepstream-app/config_tracker_NvDCF_perf.yml"
THROW_DIRS = {"both": ("in", "out"), "in": ("in",), "out": ("out",)}
THROWER_WINDOW_S = 1.0                                # a person near the wall within 1 s of the throw (the user, 5 Dec 2026;
                                                      # was 60 s before it, 29 Nov 2026; the spec's person_lookback_s was 8 s)
NEAR_KEEP_S = 120.0                                   # how long the near-wall sightings are kept (a throw is decided late)
THROWER_NEAR_FH = 0.25                                # (5 Dec 2026, the user) the thrower's box within this many frame heights
THROWER_REACH_H = 2.0                                  # … or within 2× the person's own box height
THROWER_BACK_F = 25                                   # (5 Dec 2026) … or the throw's arc, followed BACK up to 25 frames (1 s)
GATE_UNSURE_MAX_S = 60.0                              # (6 Dec 2026, alert #105) a held crossing at a gate that counts as
                                                      # closed only because it was COVERED (unsure after open) waits until
                                                      # the gate is seen again, at most this long, then it is written
GATE_HOLD_S = 10.0                                    # (5 Dec 2026, the user) a person crossing the line on a CLOSED gate's
                                                      # segment: the alert waits this long — the gate check needs ~6 s to
                                                      # call an opening gate OPEN; opened meanwhile → a walk-through, dropped
THROWER_ARC_PX = 0.10                                 # before it was first seen, passes within max(his box height, 0.10 frame
                                                      # heights) of his box (a high throw over the gate lands far from him)
                                                      # of where the object crossed the line — not anyone anywhere in the region
LANDING_EVERY_S = 1.0                                 # spec anomaly.check_interval_s
LANDING_SHM = f"{SHM}/perimeter_landing"
LANDING_STATE = f"{SHM}/perimeter_landing_state.json"
SUPPRESS_LABELS = {"train"} | Z.VEHICLE_LABELS          # moving vehicles: never a landed object (+ a site model's "vehicle")
COUNT_COL = (255, 220, 0)                                 # BGR: the counting lines (cyan), as the zone editor
ZONE_COL = {"alert": (40, 40, 220), "watch": (220, 140, 40), "near": (247, 85, 168), "inside": (212, 182, 6), "ignore": (90, 90, 90),
            "band": (21, 204, 250), "landing": (22, 204, 132), "gate": (255, 255, 255)}                  # BGR, as the zone editor
COLORS = {Z.BREACH: (64, 64, 255), Z.OUTSIDE_PERSON: (0, 170, 255), Z.OUTSIDE_OBJECT: (0, 200, 255),
          Z.ZONE_PERSON: (230, 150, 40), Z.ZONE_OBJECT: (230, 170, 80)}   # BGR
PARKED_CLASS = "parked-vehicle"                   # (6 Dec 2026) Unattended vehicle pictures: <camera>_parked-vehicle_<time>.jpg
COLORS[PARKED_CLASS] = (0, 140, 255)
PLAIN = {Z.BREACH: "Breach", Z.OUTSIDE_PERSON: "Person outside", Z.OUTSIDE_OBJECT: "Object outside",   # alert pictures'
         Z.ZONE_PERSON: "Person in alert area", Z.ZONE_OBJECT: "Object in alert area"}                 # box words
_LOG_LOCK = threading.Lock()


def log(*a):
    with _LOG_LOCK:
        print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def setp(el, k, v):
    try: el.set_property(k, v)
    except TypeError: pass


def draw_zones(img, zone):
    h, w = img.shape[:2]
    P = lambda p: (int(p[0] * w), int(p[1] * h))
    over = img.copy()
    col = ZONE_COL
    for r in Z.regions(zone):
        if r["kind"] not in Z.DETECTION_KINDS:          # band / landing: outlined only (the picture stays readable)
            cv2.fillPoly(over, [np.array([P(p) for p in r["points"]], np.int32)], col.get(r["kind"], (160, 160, 160)))
    cv2.addWeighted(over, 0.28, img, 0.72, 0, img)
    for r in Z.regions(zone):
        pts = np.array([P(p) for p in r["points"]], np.int32)
        cv2.polylines(img, [pts], True, col.get(r["kind"], (160, 160, 160)), 2, cv2.LINE_AA)
        x, y = pts[:, 0].min(), pts[:, 1].min()
        cv2.putText(img, r["name"], (int(x) + 4, int(y) + 16), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 2, cv2.LINE_AA)
    for q in Z.perimeters(zone):                      # every perimeter line (several since 4 Dec 2026) + its outside side
        cv2.polylines(img, [np.array([P(p) for p in q["points"]], np.int32)], False, (0, 200, 255), 3, cv2.LINE_AA)
        if q["outside"]:
            c = P(q["outside"]); cv2.circle(img, c, 7, (0, 200, 255), -1, cv2.LINE_AA)
            cv2.putText(img, "OUTSIDE", (c[0] + 10, c[1] + 5), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 200, 255), 2, cv2.LINE_AA)
    draw_counts(img, zone)


def draw_counts(img, zone, hit=None):
    """the counting lines with an arrow to their In side; hit = the line name just crossed (drawn thicker)"""
    h, w = img.shape[:2]
    P = lambda p: (int(p[0] * w), int(p[1] * h))
    for c in Z.count_lines(zone):
        pts = [P(p) for p in c["points"]]
        cv2.polylines(img, [np.array(pts, np.int32)], False, COUNT_COL, 4 if c["name"] == hit else 2, cv2.LINE_AA)
        i = (len(pts) - 1) // 2
        a, b = np.array(pts[i], float), np.array(pts[i + 1], float)
        m = (a + b) / 2
        n = np.array([-(b - a)[1], (b - a)[0]]); n = n / (np.linalg.norm(n) or 1) * 28
        if Z.VehicleCounter._side(((m + n)[0] / w, (m + n)[1] / h), c["points"]) != Z.VehicleCounter._side(c["in"], c["points"]):
            n = -n
        cv2.arrowedLine(img, tuple(int(v) for v in m), tuple(int(v) for v in m + n), COUNT_COL, 2, cv2.LINE_AA, tipLength=0.35)
        tx, ty = tuple(int(v) for v in m + n * 1.25)
        cv2.putText(img, f"{c['name']} IN", (tx - 20, ty + 5), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(img, f"{c['name']} IN", (tx - 20, ty + 5), cv2.FONT_HERSHEY_SIMPLEX, 0.5, COUNT_COL, 1, cv2.LINE_AA)


def back_arc(track, frames=THROWER_BACK_F):
    """(5 Dec 2026, the user's throw over the closed main gate: it crossed the line ~350 px from where he stood) the
    throw's path followed BACK in time: x straight, y a parabola (gravity) fitted to the seen points → the points up to
    `frames` frames before it was first seen, or None (too few points / not falling like a throw)"""
    try:
        if not track or len(track) < 5:
            return None
        f = np.array([p[0] for p in track], float); x = np.array([p[1] for p in track], float)
        y = np.array([p[2] for p in track], float)
        t = f - f[0]
        ax, ay = np.polyfit(t, x, 1), np.polyfit(t, y, 2)
        if ay[0] <= 0:                                     # not pulled down: no throw arc to follow back
            return None
        ts = np.arange(-frames, 1, dtype=float)
        return np.stack([np.polyval(ax, ts), np.polyval(ay, ts)], 1)
    except Exception:
        return None


def arc_near(arc, b, tol) -> bool:
    """any point of the arc within tol pixels of box b (l, t, w, h)"""
    dx = np.maximum(np.maximum(b[0] - arc[:, 0], arc[:, 0] - (b[0] + b[2])), 0.0)
    dy = np.maximum(np.maximum(b[1] - arc[:, 1], arc[:, 1] - (b[1] + b[3])), 0.0)
    return bool((dx * dx + dy * dy).min() <= tol * tol)


class App:
    def __init__(self, args):
        self.cfg = json.load(open(args.config))
        self.pgie_cfg = args.pgie
        self.srcs = [dict(s) for s in self.cfg["streams"]]
        if not self.srcs: sys.exit("no enabled cameras")
        self.cams = [s["name"] for s in self.srcs]
        self.labels = self.cfg.get("labels") or ["person"]
        self.incoming = self.cfg.get("incoming") or f"{DATA}/incoming"
        self.save_every = float(self.cfg.get("save_every_s", 5))
        self.zones_file = self.cfg.get("zones_file") or f"{DATA}/ds/zones.json"
        self.zones, self.zones_mtime = {}, 0.0
        self.reload_zones()
        mc = self.cfg.get("mode") or {}
        self.modes = {c: ModeDetector(mc.get("night_saturation_max", 12), mc.get("hysteresis_s", 30)) for c in self.cams}
        self.sampler = Sampler(self.cfg.get("sampling_file") or f"{DATA}/ds/run/sampling.json",
                               owner=int(os.environ.get("CAPTURES_UID", "1000")), log=log)
        self.sampler.reload()
        self.parked = Parked()                            # parked bikes / cars: normal scene for the sampler
        # (6 Dec 2026, the user) Unattended vehicle: the same vehicle standing still for the Alert settings' time (default
        # 10 min) on any camera → one picture; kept across restarts (ds/parked_vehicles.json)
        self.vparked = ParkedVehicles(self.cfg.get("parked_vehicles_file") or f"{DATA}/ds/parked_vehicles.json", log=log)
        self.vparked_times = (self.cfg.get("landing_dir") or f"{DATA}/ds/landing") + "/alert_times.json"
        self.vparked_mtime, self.vparked_check = None, 0.0
        n = len(self.srcs)
        self.loop_files = bool(self.cfg.get("loop_files", True))
        self.drop = int(self.cfg.get("frame_skip", 2))
        self.any_live = any(s["type"] == "rtsp" for s in self.srcs)
        self.bins, self.mux_pads = [None] * n, [None] * n
        self.pad_cam = {i: i for i in range(n)}           # muxer input number -> camera (a reconnect alternates i / i+n)
        self.held = [None] * n                            # (old source, its muxer input) kept until the camera's new source links
        self.last_buf, self.started_at = [0.0] * n, [0.0] * n
        self.src_frames, self.online, self.gen, self.reconnects = [0] * n, [False] * n, [0] * n, [0] * n
        self.reach, self.reach_busy, self.outage = [None] * n, [False] * n, [0] * n
        self.last_snap, self.seq = {}, 0
        self.policy = SavePolicy(every=self.save_every)
        self.counts = collections.Counter()               # (camera, class) → images saved this run
        self.fps_cnt, self.fps = collections.Counter(), {}
        self.frames, self.started = 0, datetime.now().isoformat(timespec="seconds")
        self.disk_low, self.stopping, self.stall, self.fatal = False, False, False, False
        self.beat, self.quit_at = time.monotonic(), None         # fail-safe watchdog (watchdog()): main-loop heartbeat,
        self.closing = {}                                          # when the shutdown began; old sources being closed
        self.state_lock = threading.Lock()                         # closing an old source ↔ shutting the pipeline down
        self.exit_reason = "eos"
        self._wd = (0, 0, time.monotonic())
        os.makedirs(SNAPS, exist_ok=True); os.makedirs(self.incoming, exist_ok=True)
        self.crossing = Z.LineCrossing()
        self.gates = G.GateMonitor(self.cfg.get("gates_dir") or f"{DATA}/ds/gates")   # gate open / closed (5 Dec 2026)
        self.glare = {}                                    # camera → (big glare blobs of the last snapshot, time) (6 Dec)
        self.glare_logged = {}                             # (camera, track) → time a climber in glare was last logged
        self.unsure_logged = set()                         # held items already logged as waiting for a covered gate
        self.climb_held = {}                               # (camera, track) → monotonic time a climber on a gate was held
        self.cross_held = []                               # (camera, t, object, gate, segment, jpg, wall, objs): GATE_HOLD_S
        self.gate_off, self.gate_state = {}, {}            # camera → {(perimeter, segment): gate} silenced / {gate: state}
        cc = self.cfg.get("climb_cfg") or {}                # optional: {"hold_s": 2.0, "gap_s": 0.6} (zones.ClimbHold)
        self.climb = Z.ClimbHold(**{k: float(cc[k]) for k in ("hold_s", "gap_s", "forget_s", "anon_r") if k in cc})
        self.counter = Z.VehicleCounter()                  # vehicles over the counting lines (the Vehicles tab)
        self.vcount = collections.Counter()                # (camera, line, in|out) → this run
        self.throws_dir = self.cfg.get("throws_dir") or f"{DATA}/ds/throws"
        self.keep_days = int(self.cfg.get("keep_days", 30) or 0)
        self.throw_cfg = self.cfg.get("throw_cfg") or {}
        self.throw_cams = [s["name"] for s in self.srcs if s.get("throw")]
        self.throw_det, self.throw_q, self.throw_cv = {}, {}, threading.Condition()
        self.full_want, self.full_got, self.full_cv = set(), {}, threading.Condition()   # a throw's colour frame (alert)
        self.throw_n = collections.Counter()               # camera → throws, dropped frames, frames fed
        self.cam_frame = collections.Counter()
        self.pts_no = [dict() for _ in range(n)]           # camera → {buffer PTS: its camera frame number} (newest 256)
        self.last_pts, self.cam_no = [None] * n, [0] * n    # camera frame number from the PTS (gaps = skipped frames)
        self.pts_dt = [collections.deque(maxlen=100) for _ in range(n)]   # recent PTS steps (ns): the frame duration
        self.pts_hit, self.pts_miss = [0] * n, [0] * n     # throw frames numbered by PTS / by count (PTS not found)
        self.src_fps = [0.0] * n                           # camera frames per second (from its PTS steps)
        self.jb_drops = [collections.Counter() for _ in range(n)]   # RTSP jitterbuffer "packets dropped" messages by reason
        self.cam_i = {s["name"]: i for i, s in enumerate(self.srcs)}
        self.throw_day = None
        self.near_seen = {}                                # camera → deque of monotonic times a person was near the wall
        self.land = {}                                     # camera → landing layout (cameras with a landing zone)
        self.land_last, self.land_proc, self.land_starts, self.land_next = {}, None, collections.deque(maxlen=10), 0.0
        self.banks_dir = self.cfg.get("banks_dir") or f"{DATA}/ds/banks"
        self.build_landing()
        self.build_throw_detectors()
        for c in self.throw_cams:
            self.throw_q[c] = collections.deque()
            threading.Thread(target=self.throw_worker, args=(c,), daemon=True, name=f"throw-{c}").start()
        self.loop = GLib.MainLoop(); self.build()

    def reload_zones(self):
        try:
            m = os.stat(self.zones_file).st_mtime
        except OSError:
            return
        if m == self.zones_mtime: return
        try:
            self.zones = json.load(open(self.zones_file)); self.zones_mtime = m
            if hasattr(self, "throw_det"):
                self.build_throw_detectors()
            if hasattr(self, "land"):
                self.build_landing()
            log("zones loaded:", ", ".join(f"{c} ({len(Z.regions(z or {}))} region(s), line {'yes' if (z or {}).get('line') else 'no'})"
                                         for c, z in self.zones.items() if c in self.cams) or "none for these cameras")
        except Exception as e:
            log("zones file not read:", repr(e))

    # ---- throw over the wall: one detector + worker per throw camera
    def build_throw_detectors(self):
        for c in self.throw_cams:
            way = next((s.get("throw_dir") for s in self.srcs if s["name"] == c), None) or "both"
            d = ThrowDetector(self.zones.get(c) or {}, {**self.throw_cfg, "dirs": THROW_DIRS.get(way, THROW_DIRS["both"])},
                              (MUX_W, MUX_H), camera=c)
            self.throw_det[c] = d
            log(f"THROW {c}: " + (f"watching the band {d.box} (every frame), thrown {' and '.join(d.c['dirs'])}" if d.ok else
                                  "throw detection on, but no throw band / perimeter line / outside point drawn: idle"))

    # ---- landing / left objects: the worker process (landing.py) gets one picture per camera about every second
    def build_landing(self):
        land = {}
        for c in self.cams:
            try:
                lay = landing_layout(self.zones.get(c) or {})
            except Exception as e:
                log(f"LANDING {c}: zones not usable: {e!r}"); continue
            if lay["tiles"]:
                land[c] = lay
        if set(land) != set(self.land):
            if self.land_proc is not None:
                self.stop_landing()                        # other cameras: the worker starts again with them (10 s)
            log("LANDING: " + (", ".join(f"{c} ({len(l['zones'])} zone(s): {', '.join(z['name'] + ' ' + (z['side'] or '?') for z in l['zones'])}; "
                                         f"{len(l['tiles'])} tiles)" for c, l in land.items()) or "no camera has a landing zone"))
        self.land = land

    def landing_wanted(self):
        """the worker runs while a camera with a landing zone has a memory (day or night) — no memory, no GPU used"""
        return any(os.path.isfile(os.path.join(self.banks_dir, c, m, "meta.json")) for c in self.land for m in ("day", "night"))

    def manage_landing(self):
        """every RECONNECT_S: start / restart / stop the landing worker (fail-safe: back-off when it keeps stopping)"""
        p = self.land_proc
        if p is not None and p.poll() is not None:
            log(f"LANDING worker stopped (code {p.returncode})" + (" - starting it again" if self.landing_wanted() else ""))
            self.land_proc = p = None
            n = sum(1 for t in self.land_starts if time.monotonic() - t < 600)
            self.land_next = time.monotonic() + min(300, 10 * 2 ** max(0, n - 1))
        want = self.landing_wanted() and not self.stopping
        if p is None and want and time.monotonic() >= self.land_next:
            self.start_landing()
        elif p is not None and not want:
            log("LANDING: no memory for any camera any more - worker stopped"); self.stop_landing()

    def start_landing(self):
        import subprocess
        run = {"cameras": sorted(self.land), "zones_file": self.zones_file, "banks_dir": self.banks_dir,
               "throws_dir": self.throws_dir, "incoming": self.incoming, "landing_dir": self.cfg.get("landing_dir") or f"{DATA}/ds/landing",
               "feedback_file": self.cfg.get("feedback_file") or f"{DATA}/feedback/feedback.jsonl", "keep_days": self.keep_days,
               "cfg": self.cfg.get("landing_cfg") or {}}
        rf = os.path.join(os.path.dirname(os.path.abspath(self.pgie_cfg)), "landing_run.json")
        try:
            with open(rf + ".tmp", "w") as f:
                json.dump(run, f, indent=1)
            os.replace(rf + ".tmp", rf)
            os.makedirs(LANDING_SHM, exist_ok=True)
            # no preexec_fn (not safe with this many threads): the worker itself asks the kernel for SIGTERM when this
            # process dies and checks that its parent is still this pid
            self.land_proc = subprocess.Popen([sys.executable, "-u", os.path.join(os.path.dirname(os.path.abspath(__file__)), "landing.py"),
                                               "--config", rf, "--parent", str(os.getpid())], stdout=sys.stdout, stderr=subprocess.STDOUT)
            self.land_starts.append(time.monotonic())
            log(f"LANDING worker started (pid {self.land_proc.pid}) for {', '.join(sorted(self.land))}")
        except Exception as e:
            log(f"LANDING worker not started: {e!r}"); self.land_next = time.monotonic() + 60

    def stop_landing(self):
        p, self.land_proc = self.land_proc, None
        if p is None or p.poll() is not None:
            return
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            try: p.kill()
            except Exception: pass

    def feed_landing(self, cam, full, boxes, now, wall):
        """the landing worker's picture of this camera: the tiles' part at full size, the whole frame at 960x540, the
        people / vehicles (their spots never count). Written to /dev/shm, picture first, its description last."""
        lay = self.land.get(cam)
        if lay is None:
            return
        x0, y0, x1, y1 = lay["crop"]
        md = self.modes[cam]
        people = [[round(b[0]), round(b[1]), round(b[2]), round(b[3]), lab] for b, _c, lab, _f in boxes
                  if Z.target_of(lab) == "person" or (lab or "").lower() in SUPPRESS_LABELS]
        meta = {"camera": cam, "ts": wall.isoformat(timespec="milliseconds"), "mono": now, "mode": md.mode,
                "mode_age_s": round(now - md.since, 1) if md.since is not None else None, "mode_switched": md.switches > 0,
                "crop": [x0, y0, x1, y1], "people": people}
        try:
            for name, arr in ((f"{cam}.npy", full[y0:y1, x0:x1]),
                              (f"{cam}.view.npy", cv2.resize(full, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA))):
                tmp = os.path.join(LANDING_SHM, "." + name)
                with open(tmp, "wb") as f:
                    np.save(f, np.ascontiguousarray(arr))
                os.replace(tmp, os.path.join(LANDING_SHM, name))
            tmp = os.path.join(LANDING_SHM, f".{cam}.json")
            with open(tmp, "w") as f:
                json.dump(meta, f)
            os.replace(tmp, os.path.join(LANDING_SHM, f"{cam}.json"))
        except OSError as e:
            self.throw_n[(cam, "landing_write_errors")] += 1
            if self.throw_n[(cam, "landing_write_errors")] <= 3: log(f"LANDING {cam}: picture not handed over: {e!r}")

    def landing_state(self):
        try:
            st = json.load(open(LANDING_STATE))
            if self.land_proc is None or st.get("pid") != self.land_proc.pid:
                return {}
            return st.get("cameras") or {}
        except (OSError, ValueError):
            return {}

    def throw_worker(self, cam):
        q = self.throw_q[cam]
        while True:
            with self.throw_cv:
                while not q:
                    self.throw_cv.wait(1.0)
                item = q.popleft()
            fno, t, wall, crop, persons, vehicles, mode, col = item
            det = self.throw_det.get(cam)
            if det is None or not det.ok or crop.shape != (det.box[3] - det.box[1], det.box[2] - det.box[0]):
                continue                                     # zones changed while this frame waited
            try:
                for ev in det.feed(fno, t, crop, persons, col, vehicles=vehicles):
                    self.write_throw(cam, det, ev, wall, mode)
            except Exception as e:
                log(f"THROW {cam}: worker error (carries on): {e!r}")

    def saw_near(self, cam, t, box=None, near=True):
        """a person in this camera's frame at monotonic time t, box (left, top, width, height) in frame pixels; near =
        standing in a near-wall (outside / inside) region (old entries dropped)"""
        dq = self.near_seen.setdefault(cam, collections.deque())
        dq.append((t, tuple(box) if box is not None else None, near))
        while dq and dq[0][0] < t - NEAR_KEEP_S:
            dq.popleft()

    def thrower_at(self, cam, ev) -> bool:
        """a person near the wall AT the throw: in a frame from THROWER_WINDOW_S before its start to as long after its end"""
        t0 = ev.get("t_start", 0) - THROWER_WINDOW_S
        t1 = ev.get("t_end", ev.get("t_start", 0)) + THROWER_WINDOW_S
        cx, cy = (ev.get("crossing_xy") or (None, None))[:2]
        reach = THROWER_NEAR_FH * MUX_H
        arc = back_arc(ev.get("track"))
        for t, b, near in self.near_seen.get(cam) or ():
            if not t0 <= t <= t1:
                continue
            if not near:                                   # (5 Dec 2026) not in a near-wall region (the road beside the
                if b is not None and arc is not None and \
                        arc_near(arc, b, max(b[3], THROWER_ARC_PX * MUX_H)):   # right leaf; feet cut off by the picture's
                    return True                            # edge): only if the throw's own arc, followed back, comes
                continue                                   # from him — never by standing nearby
            if b is None or cx is None:                    # no box / no crossing point known: as before (time only)
                return True
            dx = max(b[0] - cx, 0.0, cx - (b[0] + b[2]))   # distance from the crossing point to the person's box
            dy = max(b[1] - cy, 0.0, cy - (b[1] + b[3]))
            # (5 Dec 2026) the thrower stands where it went over: within THROWER_NEAR_FH of the frame height, or
            # THROWER_REACH_H of his own height (a person close to the camera is big and throws from further away:
            # the road-side camera's thrower stood ~400 px from the wall top — the user's throw test)
            if (dx * dx + dy * dy) ** 0.5 <= max(reach, THROWER_REACH_H * b[3]):
                return True
            if arc is not None and arc_near(arc, b, max(b[3], THROWER_ARC_PX * MUX_H)):
                return True
        return False

    def gate_muted(self, cam, zone, p, what):
        """(5 Dec 2026, the user) p = a point (fractions of the frame) where something went over the line: on the segment of
        an OPEN gate (gates.py) → True (logged, nothing raised)"""
        off = self.gate_off.get(cam)
        if not off or p is None:
            return False
        g = off.get(Z.segment_at(p, zone))
        if g:
            log(f"GATE {cam}: {what} at the open gate {g!r}: not alerted")
        return bool(g)

    def in_glare(self, cam, b, tid) -> bool:
        """(6 Dec 2026, the user: alerts #103 / #104 — workers behind the road-side wall in the wall floodlight's glare were
        "climbing": the glare hides the wall top, the box seems to hang over it) a climber whose feet are next to a BIG
        blown-out blob (a light shining into the camera, scene.glare_mask) is not called climbing: the camera cannot see
        whether his legs are over the wall. A lit white pillar / gate / lamp is far smaller: never glare. The last
        snapshot's mask (every 2 s; ignored when older than 10 s). Logged once a minute per person."""
        try:
            g = self.glare.get(cam)
            if not g or g[0] is None or time.monotonic() - g[1] > 10.0:
                return False
            x, y = (b[0] + b[2] / 2) * OUT_W / MUX_W, (b[1] + b[3]) * OUT_H / MUX_H
            if not near_glare(g[0], x, y):
                return False
            k, now = (cam, tid), time.monotonic()
            if now - self.glare_logged.get(k, -1e9) > 60:
                self.glare_logged[k] = now
                if len(self.glare_logged) > 500:
                    self.glare_logged = {kk: t for kk, t in self.glare_logged.items() if now - t < 300}
                log(f"GLARE {cam}: person (track {tid}) on the line next to a light shining into the camera: "
                    f"wall not visible, not called climbing")
            return True
        except Exception:
            return False

    def gate_hold(self, cam, zone, p):
        """p = where a person went over the line (fractions): on a gate's segment (that gate closed now: an open one was
        muted already) → (gate name, segment), else None"""
        try:
            if p is None or not self.gates.has(cam, zone):
                return None
            seg = Z.segment_at(p, zone)
            g = self.gates.gate_at(cam, zone, seg)
            return (g, seg) if g else None
        except Exception:
            return None

    def hold_crossings(self, cam, zone, buf, fm, boxes, objs, held_new, now, wall):
        """the crossing frame's picture (the person marked) kept with each held crossing"""
        jpg = None
        full = self.frame_copy(buf, fm)
        if full is not None:
            ok, enc = cv2.imencode(".jpg", cv2.resize(full, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA),
                                   [cv2.IMWRITE_JPEG_QUALITY, 92])     # raw: write_images draws the person's box
            jpg = enc.tobytes() if ok else None
        for o, (g, seg) in held_new:
            others = [x for x in objs if x.get("track") != o["track"]]
            self.cross_held.append((cam, now, o, g, seg, jpg, wall, others))

    def release_crossings(self, cam, now):
        """held crossings: the gate opened meanwhile (its segment silenced) → dropped; GATE_HOLD_S passed with the gate
        closed → the breach is written (its own frame and time)"""
        keep = []
        for k in [k for k, t0 in self.climb_held.items() if now - t0 > 300]:
            self.climb_held.pop(k, None)                       # (a track id is not reused within 5 min)
        self.unsure_logged = {k for k in self.unsure_logged if now - k[2] < 300}
        for item in self.cross_held:
            c, t0, o, g, seg, jpg, wall, others = item
            if c != cam:
                keep.append(item)
                continue
            off = self.gate_off.get(cam) or {}
            if seg in off:
                log(f"GATE {cam}: person (track {o['track']}) crossed at {g!r}, which opened within {now - t0:.0f} s: "
                    f"a walk-through, not alerted")
                continue
            if off:
                # (5 Dec 2026, alert #101: a man standing behind the edge-on right gate leaf while the main gate beside
                # it was being opened) another gate of this camera is open: anyone may walk in there unalerted anyway
                # (by design), so a person on the line at the closed gate next to it is gate traffic, not a climber
                log(f"GATE {cam}: person (track {o['track']}) at the closed gate {g!r} while "
                    f"{', '.join(sorted(set(map(str, off.values()))))} is open: gate traffic, not alerted")
                continue
            if now - t0 < GATE_HOLD_S:
                keep.append(item)
                continue
            # (6 Dec 2026, F6, alert #113) written only when the gate was SEEN closed during the hold: an unsure check
            # that leans open is an open gate the pictures do not know yet (gate traffic); covered / dark: waits, max
            # GATE_UNSURE_MAX_S, then written — a real climber is only delayed, never lost
            look = self.gates.looks(cam, self.zones.get(cam) or {}, g, t0 - GATE_HOLD_S)   # seen closed just before: fine
            if look == "open":
                st = (self.gate_state.get(cam) or {}).get(g) or {}
                log(f"GATE {cam}: person (track {o['track']}) at {g!r}, which was never seen closed and looks open "
                    f"(open {st.get('s_open')} / closed {st.get('s_closed')}): gate traffic, not alerted")
                continue
            if look == "unsure" and now - t0 < GATE_UNSURE_MAX_S:
                if (cam, o['track'], t0) not in self.unsure_logged:
                    self.unsure_logged.add((cam, o['track'], t0))
                    log(f"GATE {cam}: person (track {o['track']}) at {g!r}, not seen closed (covered / unsure): held "
                        f"until it is seen (max {GATE_UNSURE_MAX_S:.0f} s)")
                keep.append(item)
                continue
            if now - t0 < GATE_UNSURE_MAX_S and self.gates.unconfirmed(cam, self.zones.get(cam) or {}, g):
                # (6 Dec 2026, alert #105: the guard standing in the open right leaf covered it, the gate check fell
                # back to "closed" while unsure) not seen closed: wait until the gate is seen open (dropped above) or
                # closed (written), at most GATE_UNSURE_MAX_S — a real climber is only delayed, never lost
                if (cam, o['track'], t0) not in self.unsure_logged:
                    self.unsure_logged.add((cam, o['track'], t0))
                    log(f"GATE {cam}: person (track {o['track']}) at {g!r}, which counts as closed only because it "
                        f"was covered: held until it is seen again (max {GATE_UNSURE_MAX_S:.0f} s)")
                keep.append(item)
                continue
            log(f"CROSSED {cam}: person (track {o['track']}) crossed the perimeter line at the closed gate {g!r} "
                f"(held {GATE_HOLD_S:.0f} s, it stayed closed)")
            if jpg:
                try:
                    self.write_images(cam, [o] + others, [o["cls"]], jpg, wall)
                except OSError as e:
                    log("held crossing not written:", repr(e))
        self.cross_held = keep

    def gate_step(self, cam, zone, clean, boxes, now):
        """every snapshot (2 s): the camera's gates open / closed (gates.py) → the silenced segments + state"""
        try:
            sx, sy = OUT_W / MUX_W, OUT_H / MUX_H
            bx = [(l * sx, t * sy, w * sx, h * sy) for (l, t, w, h), _c, _lab, _f in boxes]
            for ln in self.gates.check(cam, zone, cv2.cvtColor(clean, cv2.COLOR_BGR2GRAY), bx, now):
                log(f"GATE {cam}: {ln}")
            self.gate_off[cam] = self.gates.off(cam, zone, now)
            self.gate_state[cam] = self.gates.states(cam, zone, now)
        except Exception as e:                                 # never stop the pipeline for it; fail-safe = closed
            self.gate_off[cam] = {}
            log(f"GATE {cam}: check failed, gates counted as closed: {e!r}")

    def crossed_segment(self, cam, ev, whole=False):
        """the perimeter segment (pixels) nearest to a throw's crossing point, or None; whole=True: that perimeter line's
        first → last point instead (F9: does the camera look along its wall?)"""
        try:
            cx = ev.get("crossing_xy")
            zone = self.zones.get(cam) or {}
            k = Z.segment_at((cx[0] / MUX_W, cx[1] / MUX_H), zone)
            pts = Z.perimeters(zone)[k[0]]["points"]
            a, b = (pts[0], pts[-1]) if whole else (pts[k[1]], pts[k[1] + 1])
            return (a[0] * MUX_W, a[1] * MUX_H), (b[0] * MUX_W, b[1] * MUX_H)
        except Exception:
            return None

    def write_throw(self, cam, det, ev, wall, mode):
        self.throw_n[(cam, "throws")] += 1
        weak = strong_throw(ev, self.crossed_segment(cam, ev),   # (5 Dec 2026) only a strong throw may alert
                            wall=self.crossed_segment(cam, ev, whole=True))
        ev = {**ev, "thrower": False, "weak": weak} if weak else {**ev, "thrower": self.thrower_at(cam, ev)}
        cx = (ev.get("crossing_xy") or (None, None))
        if ev["thrower"] and cx[0] is not None and \
                self.gate_muted(cam, self.zones.get(cam) or {}, (cx[0] / MUX_W, cx[1] / MUX_H), f"throw {ev.get('dir', 'in')}"):
            ev = {**ev, "thrower": False, "gate_open": True}
        day = wall.strftime("%Y%m%d")
        d = os.path.join(self.throws_dir, day)
        name = f"{cam}_{wall.strftime('%Y%m%d-%H%M%S')}-{wall.microsecond // 1000:03d}.jpg"
        ev = {**ev, "ts": wall.isoformat(timespec="milliseconds"), "mode": mode, "image": f"{day}/{name}"}
        try:
            os.makedirs(d, exist_ok=True)
            if self.throw_n[(cam, "images_" + day)] < 500:     # a storm of false ones never fills the disk
                ok, jpg = cv2.imencode(".jpg", det.review_image(ev), [cv2.IMWRITE_JPEG_QUALITY, 90])
                if ok:
                    with open(os.path.join(d, "." + name + ".part"), "wb") as f:
                        f.write(jpg.tobytes())
                    os.replace(os.path.join(d, "." + name + ".part"), os.path.join(d, name))
                    self.throw_n[(cam, "images_" + day)] += 1
                    if ev["thrower"]:                          # nobody near the wall / an open gate: logged only
                        self.throw_to_dashboard(cam, ev, self.throw_alert_jpg(cam, det, ev, wall) or jpg.tobytes(), wall, mode)
            with open(os.path.join(self.throws_dir, "events.jsonl"), "a") as f:
                f.write(json.dumps(ev) + "\n")
        except OSError as e:
            log(f"THROW {cam}: not written: {e!r}")
        log(f"THROW {cam}: thrown {ev.get('dir', 'in')}{' (person near the wall)' if ev.get('thrower') else (f' — {weak} path: not alerted' if weak else ' — nobody near the wall at the throw (±1 s): not alerted')}, {ev['curve']} over the line at {ev['crossing_xy']}, {ev['points']} points, "
            f"{ev['speed_px_f']} px/frame, fit {ev['fit_rms']} px → {ev['image']}")

    def hand_full(self, cam, buf, fm):
        """(probe) the frame a throw's alert picture is drawn on: one whole colour copy, handed to the waiting worker"""
        full = self.frame_copy(buf, fm)
        with self.full_cv:
            self.full_want.discard(cam)
            self.full_got[cam] = full
            self.full_cv.notify_all()

    def throw_alert_jpg(self, cam, det, ev, wall):
        """(throw worker) the alert's picture: the camera's next whole frame in colour (~1 frame of waiting; the last
        2-second picture if the camera sends none within 1 s) with the object in the air ringed and its path drawn
        (det.alert_image). None (the grey review picture is sent instead) only if there is no colour frame at all."""
        with self.full_cv:
            self.full_got.pop(cam, None)
            self.full_want.add(cam)
            self.full_cv.wait_for(lambda: cam in self.full_got, timeout=1.0)
            self.full_want.discard(cam)
            full = self.full_got.pop(cam, None)
        if full is None:
            full = cv2.imread(f"{SNAPS}/{cam}.clean.jpg")
        if full is None:
            log(f"THROW {cam}: no colour frame for the alert picture (the grey review picture is sent)")
            return None
        try:
            label = f"Thrown {(ev.get('dir') or 'in').upper()} over the wall  {wall.strftime('%H:%M:%S')}"
            ok, jpg = cv2.imencode(".jpg", det.alert_image(ev, full, label), [cv2.IMWRITE_JPEG_QUALITY, 80])
            return jpg.tobytes() if ok else None
        except Exception as e:                                 # never lose the alert for its picture
            log(f"THROW {cam}: alert picture not drawn: {e!r}")
            return None

    def throw_to_dashboard(self, cam, ev, jpg: bytes, wall, mode):
        """the throw → the dashboard's incoming/ like any camera image: <camera>_thrown-object_<time>.jpg (the review
        picture: the object zoomed frame by frame + its path over the line) and its frame description FIRST, one object
        marked "thrown" → the "Throw over the wall" rule (region *thrown) raises the alert. Runs in the throw worker."""
        ts = f"{wall.strftime('%Y%m%d-%H%M%S')}-{wall.microsecond // 1000:03d}"
        name = f"{cam}_thrown-object_{ts}.jpg"
        meta = json.dumps({"v": 1, "frame": f"{cam}|{wall.isoformat(timespec='milliseconds')}|throw{ev.get('track_id')}",
                           "camera": cam, "ts": wall.isoformat(timespec="milliseconds"), "mode": mode,
                           "objects": [{"label": "thrown object", "kind": "object", "regions": [], "alert": False,
                                        "outside": False, "near": False, "crossed": False, "thrown": True,
                                        "throw_dir": ev.get("dir") or "in", "thrower": bool(ev.get("thrower")),
                                        "track": ev.get("track_id"), "conf": 1.0, "box": None}]})
        try:
            side = os.path.join(self.incoming, name[:-4] + ".json")
            with open(side + ".part", "w") as f:
                f.write(meta)
            os.replace(side + ".part", side)
            tmp = os.path.join(self.incoming, f".{name}.part")
            with open(tmp, "wb") as f:
                f.write(jpg)
            os.replace(tmp, os.path.join(self.incoming, name))
            self.counts[(cam, "thrown-object")] += 1
        except OSError as e:
            log(f"THROW {cam}: not sent to the dashboard: {e!r}")

    def prune_throws(self):
        """days of review pictures older than the image retention (events.jsonl keeps its last 20 000 lines)"""
        if self.keep_days <= 0 or not os.path.isdir(self.throws_dir):
            return
        today = datetime.now().strftime("%Y%m%d")
        if self.throw_day == today:
            return
        self.throw_day = today
        cut = (datetime.now().timestamp() - self.keep_days * 86400)
        for name in os.listdir(self.throws_dir):
            p = os.path.join(self.throws_dir, name)
            if re.fullmatch(r"\d{8}", name) and os.path.isdir(p):
                try:
                    if datetime.strptime(name, "%Y%m%d").timestamp() < cut:
                        for f in os.listdir(p):
                            os.remove(os.path.join(p, f))
                        os.rmdir(p); log(f"THROW: review pictures of {name} deleted (older than {self.keep_days} days)")
                except (OSError, ValueError) as e:
                    log("THROW: old day not deleted:", repr(e))
        ev = os.path.join(self.throws_dir, "events.jsonl")
        try:
            if os.path.getsize(ev) > 8_000_000:
                lines = open(ev).read().splitlines()[-20000:]
                with open(ev + ".tmp", "w") as f:
                    f.write("\n".join(lines) + "\n")
                os.replace(ev + ".tmp", ev)
        except OSError:
            pass

    def feed_throw(self, cam, buf, fm, boxes, now, wall):
        det = self.throw_det.get(cam)
        if det is None or not det.ok:
            return
        x0, y0, x1, y1 = det.box
        try:
            rgba = pyds.get_nvds_buf_surface(hash(buf), fm.batch_id)
            try: col = np.ascontiguousarray(rgba[y0:y1, x0:x1])          # only the band (the copy already needed)
            finally: pyds.unmap_nvds_buf_surface(hash(buf), fm.batch_id)
            crop = cv2.cvtColor(col, cv2.COLOR_RGBA2GRAY)
        except Exception as e:
            self.throw_n[(cam, "copy_errors")] += 1
            if self.throw_n[(cam, "copy_errors")] <= 3: log(f"THROW {cam}: band copy failed: {e!r}")
            return
        persons = [b for b, _c, lab, _f in boxes if Z.target_of(lab) == "person"]
        vehicles = [b for b, _c, lab, _f in boxes if Z.is_vehicle(lab)]   # (5 Dec 2026) their motion is no throw either
        i, last = self.cam_i[cam], self.cam_frame[cam]
        no = self.pts_no[i].get(fm.buf_pts)
        if no is not None and no > last:                  # the camera's own frame number: skipped frames = real gaps
            self.pts_hit[i] += 1; self.cam_frame[cam] = no
        else:
            self.pts_miss[i] += 1; self.cam_frame[cam] = last + 1
        q = self.throw_q[cam]
        with self.throw_cv:
            if len(q) >= 30:                                  # the worker is behind by a second: drop the oldest
                q.popleft(); self.throw_n[(cam, "dropped")] += 1
            # the colour copy goes along for the alert picture (kept by the detector for 16 frames); a worker behind by
            # 8+ frames gets the grey one only — the RAM stays small (alert_image then draws without the object's patch)
            q.append((self.cam_frame[cam], now, wall, crop, persons, vehicles, self.modes[cam].mode, col if len(q) < 8 else None))
            self.throw_cv.notify_all()

    # ---- pipeline (as Workplace Analytics)
    def build(self):
        Gst.init(None)
        mk = lambda f, n: Gst.ElementFactory.make(f, n) or sys.exit(f"cannot create {f}")
        self.pipe = Gst.Pipeline()
        self.mux = mux = mk("nvstreammux", "mux")
        n = len(self.srcs)
        for k, v in dict(batch_size=n, width=MUX_W, height=MUX_H, batched_push_timeout=40000,
                         live_source=1 if self.any_live else 0, enable_padding=0).items():
            mux.set_property(k.replace("_", "-"), v)
        self.pipe.add(mux)
        for i in range(n): self.make_source(i)
        pgie = mk("nvinfer", "pgie"); pgie.set_property("config-file-path", self.pgie_cfg); pgie.set_property("batch-size", n)
        trk = mk("nvtracker", "tracker")
        trk.set_property("ll-lib-file", "/opt/nvidia/deepstream/deepstream/lib/libnvds_nvmultiobjecttracker.so")
        trk.set_property("ll-config-file", self.tracker_config())
        trk.set_property("tracker-width", 640); trk.set_property("tracker-height", 384)
        conv = mk("nvvideoconvert", "conv")
        caps = mk("capsfilter", "caps"); caps.set_property("caps", Gst.Caps.from_string("video/x-raw(memory:NVMM), format=RGBA"))
        sink = mk("fakesink", "sink"); sink.set_property("sync", False); sink.set_property("async", False)
        # (7 Dec 2026, 15:15) NEWEST FRAME at the end too: the Python work per frame (zones, throw copy, pictures) runs
        # in this queue's own thread. When it is slow for a second (pictures written as a bus passes) whole batches are
        # skipped HERE; before, they waited inside the muxer / nvinfer still holding the decoders' frame memory, the
        # decoders stopped, the RTSP input threw data away on BOTH cameras at once (117–139 times a minute, 15:09–15:11)
        # and the pictures broke (vehicle photos, throws).
        oq = mk("queue", "newest_out")
        Gst.util_set_object_arg(oq, "leaky", "downstream")
        oq.set_property("max-size-buffers", 1 if NEWEST_FRAME else 4); oq.set_property("max-size-bytes", 0); oq.set_property("max-size-time", 0)
        if not NEWEST_FRAME: Gst.util_set_object_arg(oq, "leaky", "no")
        for e in (pgie, trk, conv, caps, oq, sink): self.pipe.add(e)
        self.core = {mux, pgie, trk, conv, caps, oq, sink}
        mux.link(pgie); pgie.link(trk); trk.link(conv); conv.link(caps); caps.link(oq); oq.link(sink)
        sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self.probe, None)
        bus = self.pipe.get_bus(); bus.add_signal_watch(); bus.connect("message", self.on_msg)

    def tracker_config(self):
        """NVIDIA's NvDCF (perf) tracker settings with probationAge 0: a new object is reported from its FIRST frame —
        the default (2) holds back anything seen in only 1–2 frames, so a short / small appearance would be lost"""
        out = os.path.join(os.path.dirname(os.path.abspath(self.pgie_cfg)), "tracker_perimeter.yml")
        try:
            text = open(TRACKER).read()
            text = re.sub(r"(?m)^(\s*probationAge:\s*)\d+", r"\g<1>0", text)
            with open(out, "w") as f:
                f.write(text)
            return out
        except OSError as e:
            log("tracker config not written (NVIDIA default used):", repr(e)); return TRACKER

    def make_source(self, i):
        s = self.srcs[i]; self.gen[i] += 1; self.pts_no[i] = {}; self.last_pts[i] = None; self.pts_dt[i].clear()
        b = Gst.ElementFactory.make("nvurisrcbin", f"uri{i}_g{self.gen[i]}" if NEWEST_FRAME else f"src{i}_g{self.gen[i]}")
        b.set_property("uri", s["uri"]); setp(b, "drop-frame-interval", 0 if s.get("throw") else self.drop)
        if self.gen[i] == 1:                               # what the decoder really does (logged once per camera)
            try: d = b.get_property("drop-frame-interval")
            except TypeError: d = None
            log(f"camera {s['name']}: decoder gives " + ("every frame" if not d else f"every {d}{'nd' if d == 2 else 'rd' if d == 3 else 'th'} frame")
                + (" (throw detection)" if s.get("throw") else ""))
        setp(b, "cudadec-memtype", 0); setp(b, "disable-audio", True)
        if s["type"] == "file":
            setp(b, "file-loop", self.loop_files)
        else:
            setp(b, "latency", RTSP_LATENCY_MS)
            setp(b, "select-rtp-protocol", 0 if s.get("transport") == "udp" else 4)
        if NEWEST_FRAME:                                   # nvurisrcbin → leaky queue, in one bin named src<i>_g<gen>
            u, b = b, Gst.Bin.new(f"src{i}_g{self.gen[i]}")
            q = Gst.ElementFactory.make("queue", f"newest{i}_g{self.gen[i]}")
            Gst.util_set_object_arg(q, "leaky", "downstream")
            q.set_property("max-size-buffers", NEWEST_KEEP); q.set_property("max-size-bytes", 0); q.set_property("max-size-time", 0)
            b.add(u); b.add(q)
            u.connect("pad-added", self.on_inner_pad, b, q, i)
        b.connect("pad-added", self.on_pad, i)
        self.pipe.add(b); self.bins[i] = b; self.started_at[i] = time.monotonic()
        return b

    def on_inner_pad(self, src, pad, b, q, i):
        """NEWEST_FRAME: the camera's video → the leaky queue; the queue's output becomes the bin's pad (→ on_pad)"""
        caps = pad.get_current_caps() or pad.query_caps(None)
        if not caps.get_structure(0).get_name().startswith("video") or b.get_static_pad("src") is not None: return
        # NO Python here: this is the decoder's thread. A Python probe waits for the interpreter lock whenever the
        # pipeline is busy (pictures written as a bus passes) — that held the decoder, the RTSP input threw packets
        # away (175 times a minute at 14:52, 7 Dec 2026) and pictures broke. Frames are counted after the queue.
        if pad.link(q.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            log(f"ERROR linking camera {self.cams[i]} to its frame queue"); return
        g = Gst.GhostPad.new("src", q.get_static_pad("src")); g.set_active(True); b.add_pad(g)

    def on_pad(self, src, pad, i):
        if not NEWEST_FRAME:                               # (NEWEST_FRAME: on_inner_pad took the video pad only)
            caps = pad.get_current_caps() or pad.query_caps(None)
            if not caps.get_structure(0).get_name().startswith("video"): return
        live = self.srcs[i]["type"] == "rtsp"
        def ev(p, inf):
            if self.stopping: return Gst.PadProbeReturn.DROP
            t = inf.get_event().type
            if t == Gst.EventType.TAG: return Gst.PadProbeReturn.DROP
            if t == Gst.EventType.EOS and live and not self.stopping:
                log(f"camera {self.cams[i]} ended its stream - will reconnect"); self.last_buf[i] = 0.0
                return Gst.PadProbeReturn.DROP
            return Gst.PadProbeReturn.OK
        pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM | Gst.PadProbeType.EVENT_FLUSH, ev)
        pad.add_probe(Gst.PadProbeType.BUFFER, self.on_src_buffer, i)
        if self.mux_pads[i] is None:
            held = self.held[i][1].get_name() if self.held[i] else None   # never the input the old source still holds
            k = next(k for k in (i, i + len(self.srcs)) if f"sink_{k}" != held)
            self.mux_pads[i] = self.mux.request_pad_simple(f"sink_{k}"); self.pad_cam[k] = i
        if pad.link(self.mux_pads[i]) != Gst.PadLinkReturn.OK: log(f"ERROR linking camera {self.cams[i]}")
        if self.held[i]:                                  # the new source delivers: the old one goes 1.5 s later
            GLib.timeout_add(1500, self._dispose_source, *self.held[i], i); self.held[i] = None
        det = self.throw_det.get(self.cams[i])
        if det is not None and det.ok:                     # a fresh stream: the throw detection learns its background
            det.rewarm()                                   # again first (no false throw from the first frames)

    def on_src_buffer(self, pad, info, i):
        if self.stopping: return Gst.PadProbeReturn.DROP
        self.last_buf[i] = time.monotonic(); self.src_frames[i] += 1
        buf = info.get_buffer()
        if buf is not None and buf.pts != Gst.CLOCK_TIME_NONE:          # its camera frame number from the PTS: frames the
            lp, step = self.last_pts[i], 1                              # queue skipped are counted (throw frame numbers)
            if lp is not None and buf.pts > lp:
                dt = buf.pts - lp; dq = self.pts_dt[i]
                if dt >= 10_000_000: dq.append(dt)
                if len(dq) >= 5:
                    step = max(1, min(100, round(dt / sorted(dq)[len(dq) // 5])))
            self.last_pts[i] = buf.pts; self.cam_no[i] += step
            d = self.pts_no[i]; d[buf.pts] = self.cam_no[i]          # found again after the muxer by the PTS
            if len(d) > 256: del d[next(iter(d))]
        return Gst.PadProbeReturn.OK

    def restart_source(self, i):
        """re-create camera i. The old source stays linked to its muxer input (its data dropped) and is KEPT, input included, until
        the camera's new source delivers video (on_pad: it gets the other of the camera's two inputs i / i+n); 1.5 s
        after that the old input and source are released — no frame of theirs is on its way down the pipeline any more:
        the decoder's video memory and the muxer's own per-input copies of a camera it scales must outlive those frames.
        Released at once instead (until 28 Nov 2026) they freed memory a frame in flight still pointed to
        (NVMAP_IOC_DUP_HANDLE failed → NvVicCompose failed → nvinfer "Internal data stream error" → fatal, several scaled
        cameras reconnecting together), and released before the new source linked, the muxer was left with NO input
        → "No Sources found" → end of stream → the pipeline quit (a camera whose RTSP set-up takes > 1.5 s).
        A source that never delivered (no input) is closed at once. Errors an old source may still post are ignored
        (an older generation: on_msg)."""
        old, pad = self.bins[i], self.mux_pads[i]
        if pad is not None:
            peer = pad.get_peer()
            if peer is not None:                          # stays LINKED, its data dropped: unlinked for seconds, its
                peer.add_probe(Gst.PadProbeType.DATA_DOWNSTREAM,   # frames got "not linked" and the RTSP source began
                               lambda *_: Gst.PadProbeReturn.DROP)  # closing itself → deadlock with our close (28 Nov, gdb)
            self.mux_pads[i] = None
            if self.held[i]:                              # (cannot happen: a linked source released the older one)
                self._dispose_source(*self.held[i], i)
            self.held[i] = (old, pad)
        else:
            self._dispose_source(old, None, i)
        self.reconnects[i] += 1; self.outage[i] += 1
        self.make_source(i).sync_state_with_parent()

    def _dispose_source(self, old, pad=None, i=None):
        """the old source is closed in its OWN thread, never in the main loop: closing a connection to a camera that
        stopped sending without hanging up (cable cut, frozen camera) can wait a long time inside the RTSP source,
        and the main loop runs everything else (reconnects, state, stop). watchdog() restarts the pipeline cleanly
        when such closings pile up."""
        name = old.get_name(); self.closing[name] = (time.monotonic(), i)
        def run():
            out = False
            with self.state_lock:                         # taken out of the pipeline never at the same time as the
                try:                                      # pipeline's shutdown (the same element changed from two
                    if self.quit_at is None:              # threads aborted the process); shutting down: the
                        if pad is not None:               # pipeline's own NULL closes it
                            peer = pad.get_peer()
                            if peer is not None: peer.unlink(pad)
                            pad.send_event(Gst.Event.new_flush_start()); pad.send_event(Gst.Event.new_flush_stop(False))
                            self.mux.release_request_pad(pad)
                        self.pipe.remove(old); out = True
                except Exception as e:
                    log("old camera source not removed:", repr(e))
            if out:                                       # closed OUTSIDE the lock, no longer in the pipeline: one slow
                try:                                      # close never holds up the next ones or the shutdown
                    old.set_state(Gst.State.NULL)
                except Exception as e:
                    log("old camera source not closed:", repr(e))
            t0 = self.closing.pop(name, (time.monotonic(), i))[0]
            if time.monotonic() - t0 > 10: log(f"old connection {name} closed after {time.monotonic() - t0:.0f} s")
        threading.Thread(target=run, daemon=True, name=f"close-{name}").start()
        return False

    def watch_sources(self):
        self.beat = time.monotonic()
        if self.stopping: return True
        now = time.monotonic()
        for i, s in enumerate(self.srcs):
            alive = now - self.last_buf[i] < RECONNECT_S
            if alive != self.online[i]:
                self.online[i] = alive
                log(f"CAMERA {'ONLINE' if alive else 'OFFLINE'}: {s['name']}")
                if alive: self.outage[i] = 0
            if s["type"] == "rtsp" and not alive and now - self.started_at[i] >= RETRY_S - 1 \
                    and (self.reach[i] is None or now - self.reach[i][0] >= RETRY_S - 1):
                self.check_reachable(i)
        self.reload_zones()
        self.sampler.reload()
        try: self.manage_landing()
        except Exception as e: log(f"LANDING: {e!r}")
        return True

    def check_reachable(self, i):
        if self.reach_busy[i]: return
        u = urlparse(self.srcs[i]["uri"])
        try: host, port = u.hostname, u.port or 554
        except ValueError: host, port = None, 554
        if not host: GLib.idle_add(self._reconnect, i); return
        self.reach_busy[i] = True
        def run():
            ok = False
            try:
                with socket.create_connection((host, port), timeout=3): ok = True
            except OSError: pass
            prev = self.reach[i]
            self.reach[i] = (time.monotonic(), ok); self.reach_busy[i] = False
            if ok: GLib.idle_add(self._reconnect, i)
            elif prev is None or prev[1]: log(f"camera {self.cams[i]} not reachable ({host}:{port}) - checked every {RETRY_S} s")
        threading.Thread(target=run, daemon=True, name=f"reach{i}").start()

    def _reconnect(self, i):
        if self.stopping or time.monotonic() - self.last_buf[i] < RECONNECT_S: return False
        try:
            self.restart_source(i)
            if self.outage[i] <= 3 or self.outage[i] % 30 == 0: log(f"reconnecting {self.cams[i]} (attempt {self.reconnects[i]})")
        except Exception as e: log(f"reconnect {self.cams[i]} failed: {e!r}")
        return False

    def source_index(self, el):
        while el is not None:
            m = re.match(r"src(\d+)_g(\d+)$", el.get_name() or "")
            if m: return int(m.group(1)), int(m.group(2))
            el = el.get_parent()
        return None

    def on_msg(self, bus, msg):
        t = msg.type
        if t == Gst.MessageType.EOS:
            log("EOS - stopped" if self.stopping else "EOS - all sources finished")
            self.quit_at = self.quit_at or time.monotonic(); self.loop.quit()
        elif t == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            if msg.src in self.core or msg.src is self.pipe:
                log("FATAL", msg.src.get_name(), err.message, (dbg or "")[:300]); self.fatal = True; self.exit_reason = "fatal"
                self.quit_at = self.quit_at or time.monotonic(); self.loop.quit()
                return
            si = self.source_index(msg.src)
            if si is not None and si[1] == self.gen[si[0]]:
                log(f"camera {self.cams[si[0]]} error (pipeline keeps running): {err.message}"); self.last_buf[si[0]] = 0.0
        elif t == Gst.MessageType.WARNING:
            w, _ = msg.parse_warning(); log("WARN", msg.src.get_name(), w.message)
        elif t == Gst.MessageType.ELEMENT:
            st = msg.get_structure()
            if st is not None and st.get_name() == "drop-msg":          # the RTSP jitterbuffer threw packets away
                si = self.source_index(msg.src)
                if si is not None:
                    try: why = str(st.get_value("reason"))
                    except Exception: why = "?"
                    self.jb_drops[si[0]][why] += 1

    # ---- per batch: zones → images
    def probe(self, pad, info, _):
        buf = info.get_buffer()
        batch = pyds.gst_buffer_get_nvds_batch_meta(hash(buf)); lf = batch.frame_meta_list
        while lf:
            fm = pyds.NvDsFrameMeta.cast(lf.data)
            try: self.frame(buf, fm)
            except Exception as e: log("probe error:", repr(e))
            lf = lf.next
        return Gst.PadProbeReturn.OK

    def frame(self, buf, fm):
        cam = self.cams[self.pad_cam.get(fm.pad_index, fm.pad_index % len(self.cams))]; self.frames += 1; self.fps_cnt[cam] += 1
        zone = self.zones.get(cam) or {}
        objs, boxes, counted = [], [], []
        held_new = []                                         # crossings on a closed gate's segment, held GATE_HOLD_S
        veh = []                                              # (5 Dec 2026) this frame's vehicle boxes: a rider is no climber
        lo = fm.obj_meta_list
        while lo:
            o = pyds.NvDsObjectMeta.cast(lo.data)
            if 0 <= o.class_id < len(self.labels) and Z.is_vehicle(self.labels[o.class_id]):
                r = o.rect_params; veh.append((r.left, r.top, r.width, r.height))
            lo = lo.next
        lo = fm.obj_meta_list
        while lo:
            o = pyds.NvDsObjectMeta.cast(lo.data); r = o.rect_params
            lab = self.labels[o.class_id] if 0 <= o.class_id < len(self.labels) else str(o.class_id)
            b = (r.left, r.top, r.width, r.height)
            tid = int(o.object_id) if o.object_id < 2**53 else None
            # climbing (5 Dec 2026): on the line the climber's way (legs / hips) for CLIMB_HOLD_S, the same person
            climbing = self.climb.update(cam, tid, Z.climb_pose(lab, b, zone, MUX_W, MUX_H, off=self.gate_off.get(cam) or ())
                                         and not Z.on_vehicle(b, veh),
                                         ((b[0] + b[2] / 2) / MUX_W, (b[1] + b[3]) / MUX_H), time.monotonic()) \
                if Z.target_of(lab) == "person" else None
            if climbing and self.in_glare(cam, b, tid):
                climbing = False                               # (6 Dec 2026) the wall under him is blown out: not seen
            d = Z.describe(lab, b, zone, MUX_W, MUX_H, climbing=climbing)
            if climbing and d and d.get("alert") and tid is not None:
                # (5 Dec 2026, the user: alerts #82 / #94 — a person at a gate that was being opened was "climbing" 2 s
                # in, the gate check calls it open after ~6 s): on a gate's segment a climber is held GATE_HOLD_S like a
                # crossing, dropped if the gate opens meanwhile; one hold per tracked person
                key = (cam, tid)
                if key not in self.climb_held:
                    gc = self.gate_hold(cam, zone, ((b[0] + b[2] / 2) / MUX_W, (b[1] + b[3] / 2) / MUX_H))
                    if gc:
                        self.climb_held[key] = time.monotonic()
                        held_new.append((dict(d, label=lab, cls=Z.cls(d), track=tid, conf=round(float(o.confidence), 3),
                                              box=[round(b[0] / MUX_W, 4), round(b[1] / MUX_H, 4), round(b[2] / MUX_W, 4),
                                                   round(b[3] / MUX_H, 4)]), gc))
                        log(f"CLIMB {cam}: person (track {tid}) on the line at the closed gate {gc[0]!r}: held "
                            f"{GATE_HOLD_S:.0f} s (an opening gate is called open after ~6 s)")
                if key in self.climb_held:
                    d = None                                   # held (or already decided): not written from here
            if Z.target_of(lab) == "person" and not Z.on_vehicle(b, veh) and self.crossing.update(   # a rider never crosses
                                                                                            # (5 Dec 2026); no-detection region: zones.py
                    cam, tid, ((b[0] + b[2] / 2) / MUX_W, (b[1] + b[3]) / MUX_H), zone, time.monotonic()) \
                    and not self.gate_muted(cam, zone, self.crossing.out_foot.get((cam, tid)), f"person (track {tid}) crossed"):
                dd = dict(d or {"kind": "person", "regions": [], "alert": False, "outside": False, "near": False})
                dd.update(alert=True, crossed=True, regions=dd["regions"] + [Z.CROSSED_REGION])
                gh = self.gate_hold(cam, zone, self.crossing.out_foot.get((cam, tid)))
                if gh:                                         # on a closed gate's segment: held (it may be opening)
                    held_new.append((dict(dd, label=lab, cls=Z.cls(dd), track=tid, conf=round(float(o.confidence), 3),
                                          box=[round(b[0] / MUX_W, 4), round(b[1] / MUX_H, 4), round(b[2] / MUX_W, 4),
                                               round(b[3] / MUX_H, 4)]), gh))
                    log(f"CROSSED {cam}: person (track {tid}) crossed the line at the closed gate {gh[0]!r}: held "
                        f"{GATE_HOLD_S:.0f} s (an opening gate is called open after ~6 s)")
                else:
                    d = dd
                    log(f"CROSSED {cam}: person (track {tid}) crossed the perimeter line")
            c = Z.cls(d) if d else None
            if Z.target_of(lab) == "person" and not Z.on_vehicle(b, veh):   # a possible thrower (a throw needs one)
                self.saw_near(cam, time.monotonic(), b,
                              Z.near_wall(((b[0] + b[2] / 2) / MUX_W, (b[1] + b[3]) / MUX_H), zone))
            if Z.is_vehicle(lab) and zone.get("counts"):
                for name, way in self.counter.update(cam, tid, ((b[0] + b[2] / 2) / MUX_W, (b[1] + b[3]) / MUX_H), zone,
                                                     time.monotonic(), box=(b[0] / MUX_W, b[1] / MUX_H,
                                                                            (b[0] + b[2]) / MUX_W, (b[1] + b[3]) / MUX_H)):
                    counted.append((name, way, lab, tid, b, float(o.confidence)))
            boxes.append((b, c, lab, o.confidence))
            if d:
                objs.append({"crossed": False, **d, "label": lab, "cls": c, "track": tid,
                             "conf": round(float(o.confidence), 3),
                             "box": [round(b[0] / MUX_W, 4), round(b[1] / MUX_H, 4), round(b[2] / MUX_W, 4), round(b[3] / MUX_H, 4)]})
            lo = lo.next
        now, wall = time.monotonic(), datetime.now()
        if held_new:
            self.hold_crossings(cam, zone, buf, fm, boxes, objs, held_new, now, wall)
        if self.cross_held:
            self.release_crossings(cam, now)
        if counted:
            self.write_counts(cam, zone, buf, fm, counted, wall)
        if self.counter.skipped:                               # one vehicle = one count: the others, for the log
            for c_cam, c_line, c_way, c_tid, why in self.counter.skipped:
                log(f"COUNT {c_cam}: vehicle (track {c_tid}) {c_way.upper()} on {c_line} not counted: {why}")
            self.counter.skipped.clear()
        if cam in self.throw_q:
            self.feed_throw(cam, buf, fm, boxes, now, wall)
            if cam in self.full_want:                          # a throw was just confirmed: its alert picture's frame
                self.hand_full(cam, buf, fm)
        rel = self.policy.release(cam, now)                    # a held frame (news that had to wait): written now
        if rel:
            r_objs, (r_jpg, r_wall), r_cls = rel
            self.write_images(cam, r_objs, r_cls, r_jpg, r_wall)
            self.policy.saved(cam, r_objs, r_cls, now)
        due, hold = self.policy.decide(cam, objs, now)         # savepolicy.py: nothing short / small / new is skipped
        if (due or hold) and self.disk_low:                    # saving paused (disk low): no frame copies for nothing
            self.policy.saved(cam, objs, due, now); due, hold = [], False
        snap = now - self.last_snap.get(cam, -1e9) >= 2.0
        land = cam in self.land and self.land_proc is not None and self.modes[cam].mode is not None \
            and now - self.land_last.get(cam, -1e9) >= LANDING_EVERY_S
        samples = [] if self.disk_low else self.sampler.due(cam, now, wall)
        if snap:                                               # (every 2 s: a few boxes, nothing to measure)
            self.parked.update(cam, [b for b, _c, lab, _f in boxes if Z.target_of(lab) != "person"], now)
        if samples and busy([b for b, _c, lab, _f in boxes
                             if Z.target_of(lab) == "person" or not self.parked.parked(cam, b, now)], zone, MUX_W, MUX_H):
            for j in samples: self.sampler.busy_now(j, cam, now)   # not a normal scene: tried again in 5 s
            samples = []
        if not (due or hold or snap or samples or land): return
        full = self.frame_copy(buf, fm)
        if full is None: return
        if land:
            self.land_last[cam] = now
            self.feed_landing(cam, full, boxes, now, wall)
        if snap or samples:                                    # day / night from a small copy (every 2 s)
            md = self.modes[cam]
            sw = md.update(saturation(cv2.resize(full, (160, 90), interpolation=cv2.INTER_AREA)), now)
            if sw: log(f"MODE {cam}: {sw} (colour saturation {md.sat})")
        for j in samples:
            try:
                name = self.sampler.save(j, cam, full, self.modes[cam].mode, self.modes[cam].sat, wall, now)
                log("NORMAL FRAME", j["id"], name)
            except OSError as e:
                log("normal frame not written:", repr(e)); self.sampler.busy_now(j, cam, now)
        if not (due or hold or snap): return
        clean = cv2.resize(full, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA)           # no drawings on it
        if snap:
            try:                                               # (6 Dec 2026) a light shining into the camera: climb check
                self.glare[cam] = (glare_mask(clean), now)
            except Exception:
                self.glare.pop(cam, None)
            if self.gates.has(cam, zone):
                self.gate_step(cam, zone, clean, boxes, now)
            elif cam in self.gate_off:                          # its gate regions removed
                self.gate_off.pop(cam, None); self.gate_state.pop(cam, None)
            try:
                self.check_parked(cam, zone, clean, boxes, wall)
            except Exception as e:
                log(f"PARKED {cam}: {e!r}")
        if snap:
            img = self.frame_image(full, zone, boxes, self.gate_state.get(cam))   # the live view: zones + every box
            self.last_snap[cam] = now
            tmp = f"{SNAPS}/{cam}.clean.tmp.jpg"; cv2.imwrite(tmp, clean, [cv2.IMWRITE_JPEG_QUALITY, 85]); os.replace(tmp, f"{SNAPS}/{cam}.clean.jpg")
            tmp = f"{SNAPS}/{cam}.tmp.jpg"; cv2.imwrite(tmp, img, [cv2.IMWRITE_JPEG_QUALITY, 80]); os.replace(tmp, f"{SNAPS}/{cam}.jpg")
        if due or hold:
            # (5 Dec 2026, the user) saved / alert pictures: the RAW frame — no regions, lines or gate marks; write_images
            # draws only the box(es) that caused each picture's class
            ok, jpg = cv2.imencode(".jpg", clean, [cv2.IMWRITE_JPEG_QUALITY, 92])   # encoded in memory: the temp name has no .jpg
            if not ok:
                log("IMAGE not encoded"); return
            if hold:
                self.policy.hold(cam, objs, (jpg.tobytes(), wall), now)
            else:
                self.write_images(cam, objs, due, jpg.tobytes(), wall)
                self.policy.saved(cam, objs, due, now)

    def write_counts(self, cam, zone, buf, fm, counted, wall: datetime):
        """one picture + description per counted crossing (the dashboard's Vehicles tab); never skipped for the save
        policy — a count is a count. The time gets +1 ms per extra crossing of the same frame (unique file names)."""
        if self.disk_low:
            for name, way, lab, tid, b, conf in counted:
                self.vcount[(cam, name, way)] += 1
                log(f"COUNT {cam}: {lab} (track {tid}) {way.upper()} on {name} (picture skipped: disk low)")
            return
        full = self.frame_copy(buf, fm)
        for k, (name, way, lab, tid, b, conf) in enumerate(counted):
            self.vcount[(cam, name, way)] += 1
            log(f"COUNT {cam}: {lab} (track {tid}) {way.upper()} on {name}")
            w = wall.replace(microsecond=min(999999, wall.microsecond + k * 1000))
            ts = f"{w.strftime('%Y%m%d-%H%M%S')}-{w.microsecond // 1000:03d}"
            meta = {"v": 1, "type": "count", "camera": cam, "ts": w.isoformat(timespec="milliseconds"), "line": name,
                    "direction": way, "label": lab, "track": tid, "conf": round(conf, 3),
                    "box": [round(b[0] / MUX_W, 4), round(b[1] / MUX_H, 4), round(b[2] / MUX_W, 4), round(b[3] / MUX_H, 4)]}
            jpg = b""
            if full is not None:
                img = cv2.resize(full, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA)
                # (5 Dec 2026, the user) no counting line on the picture: the raw frame + the counted vehicle's box
                sx, sy = OUT_W / MUX_W, OUT_H / MUX_H
                p1, p2 = (int(b[0] * sx), int(b[1] * sy)), (int((b[0] + b[2]) * sx), int((b[1] + b[3]) * sy))
                col = (60, 200, 60) if way == "in" else (40, 140, 255)
                cv2.rectangle(img, p1, p2, col, 3, cv2.LINE_AA)
                tag = f"{'CAME IN' if way == 'in' else 'WENT OUT'} - {name}"   # plain ASCII: cv2 cannot draw "·"; the page's words
                cv2.putText(img, tag, (p1[0], max(16, p1[1] - 7)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 4, cv2.LINE_AA)
                cv2.putText(img, tag, (p1[0], max(16, p1[1] - 7)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, col, 2, cv2.LINE_AA)
                cv2.putText(img, w.strftime("%d %b %Y %H:%M:%S"), (10, OUT_H - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2, cv2.LINE_AA)
                ok, enc = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
                jpg = enc.tobytes() if ok else b""
            if not jpg:
                continue
            fname = f"{cam}_vehicle-count_{ts}.jpg"
            try:
                side = os.path.join(self.incoming, fname[:-4] + ".json")
                with open(side + ".part", "w") as f:
                    json.dump(meta, f)
                os.replace(side + ".part", side)
                tmp = os.path.join(self.incoming, f".{fname}.part")
                with open(tmp, "wb") as f:
                    f.write(jpg)
                os.replace(tmp, os.path.join(self.incoming, fname))
            except OSError as e:
                log("count picture not written:", repr(e))

    def parked_time(self):
        """the Alert settings' "Unattended vehicle" time (the dashboard writes it: ds/landing/alert_times.json,
        parked_vehicle_s), looked at every 10 s"""
        t = time.monotonic()
        if t - self.vparked_check < 10:
            return
        self.vparked_check = t
        try:
            m = os.stat(self.vparked_times).st_mtime
            if m == self.vparked_mtime:
                return
            self.vparked_mtime = m
            v = float(json.load(open(self.vparked_times)).get("parked_vehicle_s"))
        except (OSError, ValueError, TypeError, AttributeError):
            return
        if 10 <= v <= 86400 and v != self.vparked.after_s:
            log(f"PARKED: unattended vehicle after {v:.0f} s (Alert settings)")
            self.vparked.after_s = v

    def check_parked(self, cam, zone, clean, boxes, wall: datetime):
        """every 2 s: this camera's vehicles (not in a no-detection region) → ParkedVehicles; a vehicle standing still
        for the set time → one picture <camera>_parked-vehicle_<time>.jpg, its object marked "parked" (age_s, since)"""
        self.parked_time()
        dets = [(b, lab, conf) for b, _c, lab, conf in boxes if Z.is_vehicle(lab)
                and not Z.ignored(((b[0] + b[2] / 2) / MUX_W, (b[1] + b[3]) / MUX_H), zone)]
        for it in self.vparked.update(cam, dets, wall.timestamp()):
            try:
                self.write_parked(cam, zone, clean, it, wall)
            except Exception as e:                     # not written: tried again at the next look
                self.vparked.unreport(cam, it)
                log(f"PARKED {cam}: picture not written: {e!r}")

    def write_parked(self, cam, zone, clean, it, wall: datetime):
        b = it.get("seen") or it["box"]
        foot = ((b[0] + b[2] / 2) / MUX_W, (b[1] + b[3]) / MUX_H)
        since = datetime.fromtimestamp(it["first"])
        age = max(0, int(wall.timestamp() - it["first"]))
        names = [r["name"] for r in Z.regions(zone) if r["kind"] not in ("ignore",) and Z.in_polygon(foot, r["points"])]
        near, out = Z.near_wall(foot, zone), bool(Z.perimeters(zone)) and Z.is_outside(foot, zone)
        # near / outside go in "where" only: the flags stay off, so no other rule (unattended object near the wall,
        # custom "outside" rules) counts this one picture as one of its observations
        o = {"label": it.get("label") or "vehicle", "kind": "object", "regions": [], "alert": False, "outside": False,
             "near": False, "crossed": False, "parked": True, "where": "near" if near else "outside" if out else None,
             "parked_regions": names, "age_s": age, "since": since.isoformat(timespec="seconds"),
             "track": it["id"], "conf": it.get("conf"),
             "box": [round(b[0] / MUX_W, 4), round(b[1] / MUX_H, 4), round(b[2] / MUX_W, 4), round(b[3] / MUX_H, 4)],
             "cls": PARKED_CLASS}
        ts = f"{wall.strftime('%Y%m%d-%H%M%S')}-{wall.microsecond // 1000:03d}"
        name = f"{cam}_{PARKED_CLASS}_{ts}.jpg"
        meta = json.dumps({"v": 1, "frame": f"{cam}|{wall.isoformat(timespec='milliseconds')}|parked{it['id']}", "camera": cam,
                           "ts": wall.isoformat(timespec="milliseconds"), "mode": self.modes[cam].mode,
                           "objects": [{k: v for k, v in o.items() if k != "cls"}]})
        ok, enc = cv2.imencode(".jpg", self.alert_picture(clean, [o], wall), [cv2.IMWRITE_JPEG_QUALITY, 88])
        if not ok:
            raise OSError("picture not encoded")
        side = os.path.join(self.incoming, name[:-4] + ".json")
        with open(side + ".part", "w") as f:
            f.write(meta)
        os.replace(side + ".part", side)
        tmp = os.path.join(self.incoming, f".{name}.part")
        with open(tmp, "wb") as f:
            f.write(enc.tobytes())
        os.replace(tmp, os.path.join(self.incoming, name))
        self.counts[(cam, PARKED_CLASS)] += 1
        log(f"PARKED {cam}: {o['label']} (#{it['id']}) standing still since {since.strftime('%H:%M:%S')} ({age // 60} min "
            f"{age % 60} s, seen in {it['hits']}/{it['looks']} looks) at {[round(x) for x in b]} → {name}")

    def write_images(self, cam, objs, classes, jpg: bytes, wall: datetime):
        """one image per class (+ the frame description, written FIRST: the image triggers the dashboard's ingest);
        the time in the name to the millisecond — images of the same second never collide"""
        ts = f"{wall.strftime('%Y%m%d-%H%M%S')}-{wall.microsecond // 1000:03d}"
        self.seq += 1
        meta = json.dumps({"v": 1, "frame": f"{cam}|{wall.isoformat(timespec='milliseconds')}|{self.seq}", "camera": cam,
                           "ts": wall.isoformat(timespec="milliseconds"), "mode": self.modes[cam].mode,
                           "objects": [{k: o.get(k) for k in ("label", "kind", "regions", "alert", "outside", "near", "crossed",
                                                              "track", "conf", "box")} for o in objs]})
        raw = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR) if jpg else None
        for c in classes:
            name = f"{cam}_{c}_{ts}.jpg"
            pic = self.alert_picture(raw, [o for o in objs if o.get("cls") == c], wall) if raw is not None else None
            if pic is not None:
                ok, enc = cv2.imencode(".jpg", pic, [cv2.IMWRITE_JPEG_QUALITY, 88])
                data = enc.tobytes() if ok else jpg
            else:
                data = jpg
            side = os.path.join(self.incoming, name[:-4] + ".json")
            with open(side + ".part", "w") as f:
                f.write(meta)
            os.replace(side + ".part", side)
            tmp = os.path.join(self.incoming, f".{name}.part")          # renamed when complete: the dashboard sees a finished file
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, os.path.join(self.incoming, name))
            self.counts[(cam, c)] += 1
            log("IMAGE", name, f"({len(objs)} object(s))")

    @staticmethod
    def alert_picture(raw, objs, wall):
        """(5 Dec 2026, the user) a saved / alert picture: the raw frame + ONLY the box(es) of what caused it (its class),
        labelled in plain words, + the time. No regions, lines, gate marks or other boxes (the live view keeps those)."""
        img = raw.copy()
        H, W = img.shape[:2]
        for o in objs:
            b = o.get("box")
            if not b:
                continue
            c = o.get("cls")
            col = COLORS.get(c, (160, 160, 160))
            p1, p2 = (int(b[0] * W), int(b[1] * H)), (int((b[0] + b[2]) * W), int((b[1] + b[3]) * H))
            cv2.rectangle(img, p1, p2, (0, 0, 0), 5, cv2.LINE_AA)
            cv2.rectangle(img, p1, p2, col, 3, cv2.LINE_AA)
            txt = PLAIN.get(c, o.get("label") or "")
            if o.get("parked") and o.get("since"):
                txt = f"Parked since {o['since'][11:16]}"
            if o.get("crossed"):
                txt = "Crossed the wall"
            elif c == Z.BREACH and Z.CROSSED_REGION in (o.get("regions") or []):
                txt = "Climbing the wall"
            y = p1[1] - 8 if p1[1] > 24 else p2[1] + 20
            cv2.putText(img, txt, (p1[0], y), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 4, cv2.LINE_AA)
            cv2.putText(img, txt, (p1[0], y), cv2.FONT_HERSHEY_SIMPLEX, 0.6, col, 2, cv2.LINE_AA)
        stamp = wall.strftime("%d %b %Y %H:%M:%S")
        cv2.putText(img, stamp, (10, H - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(img, stamp, (10, H - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2, cv2.LINE_AA)
        return img

    def flush_held(self):
        """on stop: frames still held are written (a stop right after a short appearance must not lose it)"""
        for c, _t0, o, _g, _seg, jpg, wall, others in self.cross_held:   # held gate crossings: written as breaches
            try:
                if jpg:
                    self.write_images(c, [o] + others, [o["cls"]], jpg, wall)
            except OSError as e:
                log("held crossing not written:", repr(e))
        self.cross_held = []
        for cam, q in list(self.policy.held.items()):
            while q:
                objs, (jpg, wall) = q.popleft()
                try:
                    self.write_images(cam, objs, list(dict.fromkeys(o["cls"] for o in objs)), jpg, wall)
                except OSError as e:
                    log("held frame not written:", repr(e))

    @staticmethod
    def frame_copy(buf, fm):
        """this frame, whole (streammux size 1920x1080), BGR — a copy: the buffer is handed back at once"""
        try:
            rgba = pyds.get_nvds_buf_surface(hash(buf), fm.batch_id)
            try: full = np.array(rgba, copy=True, order="C")
            finally: pyds.unmap_nvds_buf_surface(hash(buf), fm.batch_id)
        except Exception as e:
            log("frame copy failed:", repr(e)); return None
        return cv2.cvtColor(full, cv2.COLOR_RGBA2BGR)

    def frame_image(self, full, zone, boxes, gates=None):
        """the frame at 960x540 with the zones and the boxes drawn (+ each gate's state: green OPEN, white CLOSED)"""
        img = cv2.resize(full, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA)
        draw_zones(img, zone)
        for r in Z.regions(zone, "gate") if gates else ():
            st = gates.get(r["name"]) or {}
            col = (60, 220, 60) if st.get("silent") else (255, 255, 255)
            pts = np.array([(int(p[0] * OUT_W), int(p[1] * OUT_H)) for p in r["points"]], np.int32)
            cv2.polylines(img, [pts], True, col, 3, cv2.LINE_AA)
            txt = f"{r['name']}: {'OPEN - line off' if st.get('open') else 'CLOSED' + (' (line off 15 s)' if st.get('silent') else '')}"
            x, y = int(pts[:, 0].min()), int(pts[:, 1].max()) + 18
            cv2.putText(img, txt, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 4, cv2.LINE_AA)
            cv2.putText(img, txt, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, col, 2, cv2.LINE_AA)
        sx, sy = OUT_W / MUX_W, OUT_H / MUX_H
        for (l, t, w, h), cls, lab, conf in boxes:
            col = COLORS.get(cls, (160, 160, 160))
            p1, p2 = (int(l * sx), int(t * sy)), (int((l + w) * sx), int((t + h) * sy))
            cv2.rectangle(img, p1, p2, col, 2 if cls else 1, cv2.LINE_AA)
            cv2.putText(img, f"{cls or lab} {conf:.2f}", (p1[0], max(12, p1[1] - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, col, 1, cv2.LINE_AA)
        cv2.putText(img, datetime.now().strftime("%d %b %Y %H:%M:%S"), (10, OUT_H - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2, cv2.LINE_AA)
        return img

    # ---- safety (every 5 s)
    @staticmethod
    def max_temp():
        t = []
        for p in os.listdir("/sys/class/thermal"):
            try: t.append(int(open(f"/sys/class/thermal/{p}/temp").read()) / 1000)
            except Exception: pass
        return max(t) if t else None

    def safety(self):
        free = os.statvfs(self.incoming); gb = free.f_bavail * free.f_frsize / 1e9
        if gb < MIN_FREE_GB and not self.disk_low: log(f"SAFETY: free disk {gb:.1f} GB < {MIN_FREE_GB} GB -> image saving paused")
        self.disk_low = gb < MIN_FREE_GB or (self.disk_low and gb < MIN_FREE_GB + 1)
        mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo") if ":" in l}
        if mem.get("MemAvailable", 0) < RAM_FLOOR_KB and not self.stopping:
            log(f"SAFETY: only {mem.get('MemAvailable', 0)//1024} MB RAM available (< 700 MB) -> stopping cleanly"); self.stop("safety")
        temp = self.max_temp()
        if temp is not None and temp > MAX_TEMP_C and not self.stopping:
            log(f"SAFETY: temperature {temp:.0f} C > {MAX_TEMP_C} C -> stopping cleanly"); self.stop("safety")
        return gb, temp

    def stop(self, reason="stop"):
        """clean stop: EOS straight into every mux input, then shut down (as Workplace Analytics)"""
        if self.stopping: return
        self.stopping, self.exit_reason = True, reason
        try: self.vparked.save(force=True)              # standing vehicles' times survive the restart
        except Exception: pass
        self.quit_at = self.quit_at or time.monotonic()
        pads = [p for p in self.mux_pads if p is not None] + [h[1] for h in self.held if h]
        if not pads: self.loop.quit(); return
        for p in pads: p.send_event(Gst.Event.new_eos())
        GLib.timeout_add(2500, lambda: (self.loop.quit() if self.loop.is_running() else None, False)[1])

    def write_state(self):
        try:
            gb, temp = self.safety()
            pf, sf, tc = self._wd; nsf = sum(self.src_frames)
            if self.frames != pf: self._wd = (self.frames, nsf, time.monotonic())
            elif nsf - sf > 50 and time.monotonic() - tc > 60 and not self.stopping:
                log("STALL: cameras deliver frames but none processed for 60 s - exiting (code 3)"); self.stall = True; self.stop("stall")
                GLib.timeout_add_seconds(15, lambda: (log("STALL: EOS did not finish - hard exit"), os._exit(3)))
            elif nsf == sf: self._wd = (pf, nsf, time.monotonic())
            self.fps = {c: round(self.fps_cnt[c] / 5.0, 2) for c in self.cams}; self.fps_cnt.clear()
            for i, c in enumerate(self.cams):                # camera frames / s (decoded) → the throw speed scale
                dq = self.pts_dt[i]                           # the camera's frame rate, from its PTS steps
                self.src_fps[i] = round(1e9 / sorted(dq)[len(dq) // 5], 2) if len(dq) >= 5 else self.fps.get(c, 0)
                det = self.throw_det.get(c)
                if det is not None and det.ok:
                    by_pts = self.pts_hit[i] >= self.pts_miss[i]
                    det.set_fps(self.src_fps[i] if by_pts else self.fps.get(c, 0))
            mono = time.monotonic()
            land = self.landing_state()
            streams = [{"name": s["name"], "type": s["type"], "online": self.online[i], "throw": bool(s.get("throw")),
                        "mode": self.modes[s["name"]].mode, "saturation": self.modes[s["name"]].sat,
                        "reachable": None if self.reach[i] is None or self.online[i] else self.reach[i][1],
                        "last_frame_s": None if not self.last_buf[i] else round(mono - self.last_buf[i], 1),
                        "fps": self.fps.get(s["name"], 0), "camera_fps": self.src_fps[i], "reconnects": self.reconnects[i],
                        "images": {c: n for (cam, c), n in self.counts.items() if cam == s["name"]},
                        "throw_stats": self.throw_stats(s["name"]), "throw_dir": s.get("throw_dir") or "both",
                        "vehicles": {f"{ln} {way}": n for (cam, ln, way), n in self.vcount.items() if cam == s["name"]},
                        "gates": self.gate_state.get(s["name"]) or None,
                        "landing": (land.get(s["name"]) or {"status": "starting" if self.land_proc else
                                    "no memory yet (Recordings → Normal frames, then Build landing memory)"})
                                   if s["name"] in self.land else None}
                       for i, s in enumerate(self.srcs)]
            self.crossing.prune(mono)
            self.climb.prune(mono)
            self.counter.prune(mono)
            self.prune_throws()
            st = {"running": True, "started": self.started, "pid": os.getpid(), "updated": datetime.now().isoformat(timespec="seconds"),
                  "frames": self.frames, "streams": streams, "free_disk_gb": round(gb, 1), "temp_c": temp,
                  "images_paused_low_disk": self.disk_low}
            tmp = STATE + ".tmp"; json.dump(st, open(tmp, "w")); os.replace(tmp, STATE)
        except Exception as e:
            log("state write failed:", repr(e))
        return True

    def throw_stats(self, cam):
        det = self.throw_det.get(cam)
        if det is None:
            return None
        return {"watching": det.ok, "throws": self.throw_n[(cam, "throws")], "dropped": self.throw_n[(cam, "dropped")],
                "queue": len(self.throw_q.get(cam) or ()), **(det.summary() if det.ok else {})}

    def rtp_stats(self):
        """(7 Dec 2026) every minute: RTP packets lost / late per camera since the last look (from the jitterbuffer
        inside each camera's source); logged only when some were lost or late — a camera whose video gets damaged"""
        try:
            last = self.__dict__.setdefault("_rtp_last", {})
            for i, b in enumerate(self.bins):
                if b is None or self.srcs[i]["type"] != "rtsp":
                    continue
                tot = collections.Counter()
                it = b.iterate_recurse()
                while True:
                    ok, el = it.next()
                    if ok != Gst.IteratorResult.OK:
                        break
                    f = el.get_factory()
                    if f is not None and f.get_name() == "rtpjitterbuffer":
                        try:
                            if not el.get_property("post-drop-messages"): el.set_property("post-drop-messages", True)
                        except TypeError:
                            pass
                        st = el.get_property("stats")
                        for k in ("num-pushed", "num-lost", "num-late"):
                            ok2, v = st.get_uint64(k)
                            if ok2:
                                tot[k] += v
                key = (i, self.gen[i])                     # a new connection starts its own count
                prev = last.get(key, collections.Counter())
                d = {k: tot[k] - prev[k] for k in ("num-pushed", "num-lost", "num-late")}
                last[key] = tot
                if d["num-lost"] > 0 or d["num-late"] > 0:
                    log(f"RTP {self.cams[i]}: {d['num-lost']} packet(s) lost, {d['num-late']} late of {d['num-pushed']} "
                        f"in the last {RTP_STATS_S} s (video may be damaged)")
                if self.jb_drops[i]:                       # drop-on-latency: never in the stats above (7 Dec 2026)
                    why = ", ".join(f"{k} {v}" for k, v in self.jb_drops[i].most_common())
                    log(f"RTP {self.cams[i]}: video data thrown away {sum(self.jb_drops[i].values())} time(s) in the last "
                        f"{RTP_STATS_S} s ({why}; pictures damaged)")
                    self.jb_drops[i].clear()
                rep_n = self.__dict__.setdefault("_newest_rep", collections.Counter())
                if NEWEST_FRAME and rep_n[i] % 30 == 0:    # once at the start, then every 30 min
                    log(f"NEWEST FRAME {self.cams[i]}: camera {self.src_fps[i]} fps, processed {self.fps.get(self.cams[i], 0)} fps"
                        + (f"; throw frames numbered by PTS {self.pts_hit[i]} / by count {self.pts_miss[i]}" if self.cams[i] in self.throw_det else ""))
                rep_n[i] += 1
        except Exception as e:
            log("RTP stats not read:", repr(e)[:200])
        return True

    def watchdog(self):
        """fail-safe, in its own thread (works while the main loop is blocked): the pipeline never stays half-alive.
        - the main loop silent for HANG_S (watch_sources beats every RECONNECT_S) → hard exit, code 6
        - a shutdown (stop / fatal / stall) not finished within EXIT_S → hard exit (code 4 fatal, 3 stall, 6, 0 stop)
        - old camera connections still closing after CLOSE_S: logged; CLOSE_MAX of them at once → clean restart
        A hard exit marks the state file (exit reason) first; the dashboard supervisor starts the pipeline again
        (the user still wants it running) — only Stop on the page keeps it off."""
        said = set()
        while True:
            time.sleep(5)
            now = time.monotonic()
            if self.quit_at is not None and now - self.quit_at > EXIT_S:
                code = 4 if self.fatal else 3 if self.stall else 0 if self.exit_reason == "stop" else 6
                self._hard_exit(f"shutdown not finished after {EXIT_S} s", self.exit_reason, code)
            if self.quit_at is None and now - self.beat > HANG_S:
                self._hard_exit(f"main loop not responding for {int(now - self.beat)} s", "hang", 6)
            stuck = {n: v for n, v in list(self.closing.items()) if now - v[0] > CLOSE_S}
            for n in stuck:
                if n not in said:
                    said.add(n); log(f"old connection {n} still closing after {CLOSE_S} s (the pipeline carries on)")
            if len(stuck) >= CLOSE_MAX and not self.stopping:
                log(f"{len(stuck)} old camera connections will not close - restarting the pipeline cleanly")
                GLib.idle_add(lambda: (self.stop("reconnect_stuck"), False)[1])
                self.quit_at = self.quit_at or now

    def _hard_exit(self, why, reason, code):
        log(f"WATCHDOG: {why} - exiting (code {code}); the dashboard starts the pipeline again")
        try:
            st = json.load(open(STATE)) if os.path.exists(STATE) else {}
            st.update(running=False, pid=os.getpid(), exit_reason=reason, stopped=datetime.now().isoformat(timespec="seconds"))
            json.dump(st, open(STATE + ".tmp", "w")); os.replace(STATE + ".tmp", STATE)
            self.flush_held()
        except Exception:
            pass
        try: os.sync()
        except Exception: pass
        os._exit(code)

    def run(self):
        mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo") if ":" in l}
        if mem.get("MemAvailable", 0) < 1_500_000:
            sys.exit(f"SAFETY: only {mem.get('MemAvailable', 0)//1024} MB RAM available (< 1.5 GB) - not starting")
        signal.signal(signal.SIGTERM, lambda *a: (log("SIGTERM - stopping cleanly"), self.stop()))
        signal.signal(signal.SIGINT, lambda *a: (log("SIGINT - stopping cleanly"), self.stop()))
        self.safety()
        GLib.timeout_add_seconds(5, self.write_state)
        GLib.timeout_add_seconds(RECONNECT_S, self.watch_sources)
        GLib.timeout_add_seconds(RTP_STATS_S, self.rtp_stats)
        log(f"RTSP input: {RTSP_LATENCY_MS} ms buffer, late packets dropped (never behind real time)"
            + ("; newest frame: a slow moment skips whole pictures, never damages them" if NEWEST_FRAME else ""))
        log(f"starting {len(self.srcs)} camera(s): " + ", ".join(f"{s['name']} ({s['type']}{', throw detection: every frame' if s.get('throw') else ''})" for s in self.srcs)
            + f"; images every {self.save_every:g} s per camera and class → {self.incoming}")
        threading.Thread(target=self.watchdog, daemon=True, name="watchdog").start()
        self.pipe.set_state(Gst.State.PLAYING)
        try: self.loop.run()
        finally:
            self.quit_at = self.quit_at or time.monotonic()
            try: self.stop_landing()
            except Exception: pass
            got = self.state_lock.acquire(timeout=EXIT_S)  # an old source still closing first (watchdog() exits if stuck)
            self.pipe.set_state(Gst.State.NULL)
            if got: self.state_lock.release()
            self.flush_held()
            try:
                s = json.load(open(STATE)) if os.path.exists(STATE) else {}
                s.update(running=False, pid=os.getpid(), exit_reason=self.exit_reason, stopped=datetime.now().isoformat(timespec="seconds"))
                json.dump(s, open(STATE + ".tmp", "w")); os.replace(STATE + ".tmp", STATE)
            except Exception: pass
            os.sync(); log(f"stopped (exit reason: {self.exit_reason})")
            if self.stall: os._exit(3)
            if self.fatal: os._exit(4)
            if self.exit_reason == "safety": os._exit(5)
            if self.closing:                              # an old connection still closing in its thread: leave now
                sys.stdout.flush(); sys.stderr.flush(); os._exit(0)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--pgie", required=True)
    App(ap.parse_args()).run()
