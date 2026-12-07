"""Throw over the wall (PERIMETER_THROW_DETECTION_SPEC §2.1, §7.4): motion in the throw band → small moving spots →
tracks → path test. No GStreamer here: the pipeline feeds it every frame's band crop from a worker thread, the replay tool
(throw_replay.py) feeds it video files, the tests feed it made-up pictures — the same code everywhere.

    det = ThrowDetector(zone, cfg)            zone: the camera's zones (fractions: line, outside, band regions)
    events = det.feed(frame_no, t, gray_crop, persons, colour, vehicles=vehicles)
        gray_crop  the band's bounding box (det.box, streammux pixels) of this frame, 8-bit grey
        colour     optional: the same crop in colour (RGBA as the pipeline copies it, or BGR), kept for the last
                   keep_frames frames only — for the alert picture (alert_image), never for the detection
        persons    [(left, top, width, height)] person boxes of this frame in streammux pixels (their motion is ignored)
        vehicles   optional (5 Dec 2026), the same for vehicle boxes (zones.VEHICLE_LABELS: car, truck, bus, motorcycle,
                   bicycle, …): a vehicle passing along the gate is no thrown object (its motion is ignored too). A
                   keyword of its own at the end, so every older call (persons only) works as before.
        → [event] for every track that passed the path test on this frame (ThrowCandidate = ThrowConfirmed while the
          optional classifier is off, spec §7.4.6)

1 motion      MOG2 (history 300, var 25, no shadows) on the crop, only inside the band polygon(s); the first `warmup`
              frames only teach the background
2 scene gate  more than scene_change_frac of the band moving at once (headlights, IR switching, shake) → frame skipped,
              tracks kept (a throw is not lost to one bright frame)
3 spots       median 3, open + close, connected components; area blob_area_px; spots on a person (IoA > person_ioa) or
              on a vehicle (IoA > vehicle_ioa, 5 Dec 2026) dropped
4 tracks      constant-velocity prediction, greedy nearest neighbour within gate_px of the prediction; a 2-point track
              may jump up to max_step_px (no velocity known yet — a throw near the camera moves fast); max_missed_frames
5 path test   when a track ends, or has min_track_points after crossing the line (an early decision = a fast alert):
              crosses the perimeter line in a direction the camera watches (cfg "dirs": "in" = from the outside side to
              the inside, "out" = from the inside to the outside; both by default since 28 Nov 2026 — the event's "dir"
              says which) · median speed ≥ min_speed · x(t) linear and
              y(t) quadratic fit within max_fit_rms with gravity (y accelerates downwards) — or a straight line within
              the limit (accept_straight_line) · no reversal of direction · not on the same spot (min path length) ·
              OVER the line, not along it (5 Dec 2026): depth square to the crossed line ≥ min_across_px ("shallow") and
              travel ≥ min_cross_deg away from the line's direction ("parallel") — the sliding gate / a vehicle's edge
Every decided track is counted by its reason (state file: what the site's normal motion looks like).
"""
import math
import time
from collections import Counter, deque

import zones as Z

TUNED_FPS = 18.0        # (7 Dec 2026) the frame rate every px / frame limit was set at (see speed_scale)

DEFAULTS = {"history": 300, "var_threshold": 25, "warmup": 30, "scene_change_frac": 0.30, "blob_area_px": (3, 600),
            "person_ioa": 0.2, "gate_px": 60, "max_step_px": 150, "max_missed_frames": 1, "min_track_points": 3,
            "min_fit_points": 5, "min_side_points": 2, "min_speed_px_per_frame": 8.0, "max_fit_rms_px": 5.5,
            "fit_rms_per_size": 0.35, "accept_straight_line": True, "trim_from_points": (7, 10),
            "x_degree": 2, "dirs": ("in", "out"), "var_init": 0, "clutter_frac": 0.5, "stall_px": 0.5, "max_stalls": 0,
            "max_spots": 60, "max_tracks": 120, "min_path_px": 40, "stationary_after": 8, "crop_px": 96, "keep_frames": 16,
            "vehicle_ioa": 0.2, "vehicle_margin": 0.25, "min_cross_deg": 20.0, "min_across_px": 40,
            "launch_back_frames": 4, "launch_min_points": 8, "deep_across_px": 120, "parked_s": 3.0, "parked_iou": 0.7,
            "short_points": 4, "short_max_step_ratio": 1.6,
            "one_side_deep_px": 120, "one_side_min_points": 3, "one_side_min_speed": 25.0,
            "clutter_keep_big": 10, "clutter_big_area": 60, "clutter_ok_area": 60, "clutter_ok_speed": 30.0,
            "clutter_ok_points": 5, "clutter_ok_rms": 3.5, "clutter_big_cams": ["gate-camera"],
            "speed_scale": 1.0, "max_gap_frames": 8}
# speed_scale (7 Dec 2026, the user's throw tests 14:27 / 14:33 after the cameras went to 1080p 25 fps): every speed limit
# here and in STRONG is in px per frame AT TUNED_FPS (the gate camera ran ~18 fps live when they were set, 28 Nov – 6 Dec).
# At 25 fps the same throw moves 28 % less per frame and real throws fell under the limits ("weak_slow" / "weak_rough").
# set_fps() scales the measured px / frame to TUNED_FPS (speed_px_f = measured x fps / TUNED_FPS; speed_raw_px_f = measured).
# max_gap_frames: a track is not continued across more than this many frames (the pipeline skipped frames: a stall)
# one_side_* (6 Dec 2026, the user's recording 20261206-114552: a real throw IN over the main gate was seen on one side
# of the line only once — no contrast against the sunny road — and dropped as "on_the_line"): a track seen ONCE on one
# side still crossed when, on the other side, it has one_side_min_points points reaching one_side_deep_px from the
# crossing, moves at one_side_min_speed px / frame or more and has no reversal at all (grass at the wall foot jitters a
# few px, never 120). one_side_deep_px 0 = off (as before).
# short_points / short_max_step_ratio (6 Dec 2026, the user's recording 20261206-112714: a real throw OUT over the right
# pillar was in view 5 frames; the live pipeline runs the gate camera at ~18 of its 20 fps, so it had 4 points and was
# never looked at): a track of short_points (< min_fit_points) points is judged too, but only when it is very clean —
# exactly over the line (min_side_points on each side), no reversal at all, even steps (largest / smallest step <=
# short_max_step_ratio) — and it is marked "short": strong_throw then wants it fast, big and long (STRONG short_*).
# short_points 0 = off (as before).
# parked_s / parked_iou (6 Dec 2026, the user's throw-test recording 20261206-111851: a real throw over the closed main
# gate was lost because half its path passed in front of the motorbike PARKED behind the gate — its box dropped the
# spots): only MOVING vehicles drop spots (vehicle_ioa). A vehicle box that overlaps (IoU >= parked_iou) a vehicle box of
# parked_s .. parked_s + 2 s ago is parked: a still vehicle makes no motion of its own, so nothing is hidden by it.
# parked_s 0 = every vehicle drops spots (as before).
# vehicle_margin (5 Dec 2026, the user, PV model live): a vehicle box is widened by this fraction of its width / height on
# every side before the spot test — the motion at a passing vehicle's edge (a motorbike's front wheel, a tractor
# trolley's load just outside its box) made "thrown out / in" alerts at the gate opening.
# vehicle_ioa (5 Dec 2026, the user): a spot more than this much (of its own area) on a vehicle box of the frame is
# dropped, as on a person (person_ioa) — a vehicle passing along the gate (a load of drums on a tempo, the bus front)
# made "throws" on the gate camera.
# min_cross_deg / min_across_px (5 Dec 2026, the user: the sliding gate's top edge streaking along the line made "thrown
# out" alerts): a throw goes OVER the line, so the path's depth square to the line it crosses (the nearest segment at the
# crossing point; the spread of all its points measured square to that segment) must be at least min_across_px
# ("shallow": an edge gliding along the line top and wobbling a few px over it), and its travel at least min_cross_deg
# away from that segment's direction (angle of (depth, first → last point along the segment); "parallel"). Square to
# the drawn line, not "vertical": over a wall seen end-on (a near-vertical line, the user's clip 1) a real throw moves
# sideways. Measured: the user's 3 real clips 83–89° / 102–447 px, the 6 site-like test videos' throws 66–90° /
# >= 160 px, this file's straight test throw 26° / 108 px; the gate camera's sliding-gate streak 3.5° / 37 px.
# fit_rms_per_size: the fit tolerance grows with the object (max_fit_rms_px or this x its typical width, √area): the
# centre of a big motion-blurred streak wobbles a few pixels, a small dot's does not.
# blob_area_px: the spec's (3, 150) is the area of a still object; a thrown one is a motion-blurred streak (a 10 px
# object moving 30 px a frame covers ~300 px): 600 (measured on the test videos: 4 of 16 found at 150, 15 at 600).
# clutter (28 Nov 2026): a track whose points come mostly from frames with more than max_spots spots (grass in a gust,
# the background not learnt yet after a start) is not a throw — among 60 spots a frame, random ones line up into a
# "curve" now and then (seen on the Jetson: 3 tiny 5-7 px "throws" in a windy test scene). Measured on 11 videos (the
# user's 3 clips, 6 site-like test videos, 2 landing videos): clips exact, landing videos exact (were 2 extra), test
# throws 93/96 as before. var_init: MOG2's starting variance per pixel (0 = OpenCV's 15); 40 was tried and is OFF: it
# lost the user's clip 1. Left: 2 slow birds (9 px/frame) in 1 of the 6 test videos (1 with "in" only) — a Warning,
# never Critical (no landing).
# F10 (6 Dec 2026, road-side recording 20261206-142941, the user's throw at 14:30:05 never tracked live): the tree
# leaves in the wind gave > max_spots spots a frame, so only the 60 SMALLEST were kept and the big packet (~100 px) was
# dropped; and a track built mostly in such frames is rejected as "clutter". Now a cluttered frame also keeps its
# clutter_keep_big largest spots of >= clutter_big_area px, and a track that is BIG (median area >= clutter_ok_area),
# fast (>= clutter_ok_speed px/frame), >= clutter_ok_points long and a clean parabola (fit <= clutter_ok_rms) is a
# throw even when its frames were cluttered (leaves flutter in place: slow, rough, no arc). clutter_keep_big 0 /
# clutter_ok_area 0 = off (the old rule). It must still pass strong_throw to alert. clutter_big_cams: the cameras F10 is
# on for (6 Dec 2026, the user: the gate camera only — on the road camera the laptop replay of 29 site recordings lost
# real throws, e.g. 5 Dec 15:27:46, while the gate gained the user's throw of 6 Dec 12:17:10 and lost none).
# warmup: frames that only teach the background — at the start AND, since 28 Nov 2026, after every camera (re)connect
# (rewarm(): the pipeline calls it when a new source delivers — the old background and half tracks do not carry over).
# min_side_points: seen at least this often on each side of the line (before and after the crossing).
# dirs: the directions of a throw this camera reports: "in" (outside → inside: something thrown into the site) and / or
# "out" (inside → outside: something thrown out of it). The user's choice of 28 Nov 2026: both, labelled, per camera
# (the spec's §7.4 had "in" only). A crossing the camera does not watch is counted as wrong_direction.
# trim_from_points (a, b): a long path whose fit fails may set aside its worst-fitting point (a path of >= a points) or
# two (>= b points) and is fitted again with the SAME tolerance: one wrong spot picked up next to the object (tracking
# noise) or the hand still holding it at the start no longer fails a clean arc. Only after the crossing / speed / travel
# / zigzag tests passed on all points, and the rest (>= min_fit_points) must fit. Added 28 Nov 2026 after the user's
# real throw clips 2 and 3 failed "bad_fit" on exactly that (one stray point; two hand points before the release).
# x_degree: the sideways position x(t) is fitted with this degree (y(t) is always quadratic, gravity). 2 since 28 Nov
# 2026: an object flying towards / away from the camera speeds up / slows down sideways in the picture (perspective),
# and the first point is often still the accelerating hand, so a straight x(t) failed real throws (clip 3 on the
# Jetson). Direction reversals still fail (zigzag test). Measured: same throws found, 0 false alarms on the six
# site-like test videos (birds, insects, leaves, a walking person, headlights, grass in wind).
# max_fit_rms_px 5.5 (was 4.0) since 28 Nov 2026: the user's real clip 1 (thrown from right at the gate) fitted at 5.2 px
# on the Jetson's frames — its first point is the hand and the object still blurred together at the release. Margin
# measured: even 7.0 raises 0 false alarms on the six site-like test videos and no extra event on the three real clips.
# min_fit_points: a curve through 3 or 4 points always "fits" (a parabola has 3 numbers): the fit test means something
# from 5 points (the spec's 3 is the shortest track looked at; a thrown object is in view 5–15 frames).
# launch_back_frames / launch_min_points (5 Dec 2026, the user's throw OUT over the closed main gate, recording
# 20261205-155621): the hand lets go ABOVE the line (the gate top) and the arm hides the object until then, so every
# point seen is already on the far side — no crossing. A clean gravity arc of at least launch_min_points points whose
# fit, followed back up to launch_back_frames frames before its first point, lies on the other side of the line was
# LAUNCHED over it: that point is its crossing ("launched" in the metrics). Same fit tolerance as any throw.
# stationary_after (fixed 5 Dec 2026, same recording): a track is let go as standing still only when NONE of its points
# got min_path_px from its first one — a ball thrown up that falls back near where it was first seen is not standing.
# max_missed_frames: the spec's 1. A track that already has a speed is followed across that many frames without a
# spot (an object passing a dark pillar or a pole at the wall top), the search area growing with the gap.


def _fit(ts, vs, deg):
    """least-squares polynomial (numpy) → (coefficients highest first, RMS)"""
    import numpy as np
    t = np.asarray(ts, float)
    v = np.asarray(vs, float)
    if len(t) <= deg:
        return None, 0.0
    c = np.polyfit(t - t[0], v, deg)
    return c, float(np.sqrt(np.mean((np.polyval(c, t - t[0]) - v) ** 2)))


def _trimmed_fit(fr, xs, ys, k, keep, xdeg=1):
    """drop up to k points, one at a time, each time the one farthest from the current fit (x linear, y quadratic) →
    (frames, xs, ys) left, or None when fewer than keep would be left"""
    import numpy as np
    fr, xs, ys = list(fr), list(xs), list(ys)
    for _ in range(k):
        if len(fr) - 1 < keep:
            return None
        cx, _ = _fit(fr, xs, xdeg)
        cy, _ = _fit(fr, ys, 2)
        t = np.asarray(fr, float) - fr[0]
        r = np.hypot(np.polyval(cx, t) - np.asarray(xs), np.polyval(cy, t) - np.asarray(ys))
        j = int(np.argmax(r))
        del fr[j], xs[j], ys[j]
    return fr, xs, ys


def _seg_dist(x, y, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((x - a[0]) * dx + (y - a[1]) * dy) / L))
    return math.hypot(x - a[0] - t * dx, y - a[1] - t * dy)


def crossing(sides, dirs=("in", "out")):
    """sides = [True when outside] along a track → (index of the first point after the first crossing in one of the
    directions dirs, "in" | "out") or (None, None)"""
    for i in range(1, len(sides)):
        if sides[i - 1] != sides[i]:
            d = "in" if sides[i - 1] else "out"
            if d in dirs:
                return i, d
    return None, None


def across_line(pts, line, at):
    """how a track [(frame, x, y)] goes over the line segment nearest to `at` (its crossing point), in pixels →
    (angle in degrees between its travel and that segment: 0 = along it, 90 = straight across; its depth across the
    segment's line: how far the track's points lie apart measured square to it)"""
    best, seg = None, None
    for i in range(len(line) - 1):
        d = _seg_dist(at[0], at[1], line[i], line[i + 1])
        if best is None or d < best:
            best, seg = d, (line[i], line[i + 1])
    (ax, ay), (bx, by) = seg
    L = math.hypot(bx - ax, by - ay) or 1.0
    ux, uy = (bx - ax) / L, (by - ay) / L                     # along the segment
    s = [(x - ax) * -uy + (y - ay) * ux for _f, x, y in pts]  # signed distance square to it, every point
    along = abs((pts[-1][1] - pts[0][1]) * ux + (pts[-1][2] - pts[0][2]) * uy)
    across = max(s) - min(s)
    return math.degrees(math.atan2(across, along)), across


def _launch_cross(pts, zone, c, tol):
    """a clean gravity arc seen only on one side of the line whose fit, followed back up to launch_back_frames frames,
    was on the other side → (frames back, x, y, "in" | "out"), else None"""
    import numpy as np
    if len(pts) < c["launch_min_points"]:
        return None
    fr = [f for f, _x, _y in pts]
    cx, rx = _fit(fr, [x for _f, x, _y in pts], c["x_degree"])
    cy, ry = _fit(fr, [y for _f, _x, y in pts], 2)
    if cx is None or cy is None or rx > tol or ry > tol or cy[0] <= 0.05:
        return None
    first = Z.is_outside(tuple(pts[0][1:]), zone)
    for k in range(1, c["launch_back_frames"] + 1):
        x, y = float(np.polyval(cx, -k)), float(np.polyval(cy, -k))
        if Z.is_outside((x, y), zone) != first:
            d = "out" if first else "in"
            return (k, x, y, d) if d in tuple(c["dirs"]) else None
    return None


def path_test(pts, line, outside, cfg=None, areas=None):
    """pts = [(frame, x, y)] in pixels; line / outside in the same pixels; areas = the spots' areas (optional) →
    (ok, reason, metrics; metrics["dir"] = "in" | "out" once it crossed). Pure geometry (no pictures): the unit tests
    call this with made-up tracks.
    A path that passes the shape tests must also go OVER the line, not along it (5 Dec 2026, the user: the sliding gate
    and vehicles along the gate made "throws"): its depth square to the line it crosses (the nearest segment at the
    crossing) at least min_across_px ("shallow"), and its travel at least min_cross_deg away from that segment's
    direction ("parallel"). Square to the LINE, not "vertical": a wall seen end-on is a near-vertical line, and a real
    throw over it moves sideways in the picture (the user's clip 1)."""
    c = {**DEFAULTS, **(cfg or {})}
    ok, reason, m = _path_shape(pts, line, outside, c, areas)
    if ok:
        deg, across = across_line(pts, line, m["crossing_xy"])
        m["cross_deg"], m["across_px"] = round(deg, 1), round(across)
        if across < c["min_across_px"]:
            return False, "shallow", m
        if deg < c["min_cross_deg"] and across < c["deep_across_px"]:   # (5 Dec 2026) 120+ px deep over the line
            return False, "parallel", m                                  # is over it, whatever the slant (a throw in
                                                                         # over the pillar from the road at the side)
    return ok, reason, m


def _path_shape(pts, line, outside, c, areas=None):
    """path_test without the over-the-line test: crossing, travel, speed, no zigzag, the gravity fit"""
    tol = c["max_fit_rms_px"]
    if areas:
        tol = max(tol, c["fit_rms_per_size"] * math.sqrt(sorted(areas)[len(areas) // 2]))
    # (6 Dec 2026, the user's recording 20261206-114552, the throw IN at 11:47:05) a track that stands still only at its
    # END is an object that came to rest (landed, or its last spot was a still one): judge the flight before it — a
    # stall in the middle still makes it "stalled" (flickering grass)
    end = 0
    while len(pts) > 2 and pts[-1][0] - pts[-2][0] == 1 and \
            math.hypot(pts[-1][1] - pts[-2][1], pts[-1][2] - pts[-2][2]) < c["stall_px"]:
        pts, end = pts[:-1], end + 1
        if areas:
            areas = areas[:-1]
    n = len(pts)
    m = {"points": n}
    if end:
        m["end_stalls"] = end
    if n < max(c["min_track_points"], c["min_fit_points"]):
        if not (c.get("short_points") and n >= max(c["short_points"], c["min_track_points"])):
            return False, "too_short", m
        m["short"] = True                                        # (6 Dec 2026) judged, but strictly: see short_points
    zone = {"line": line, "outside": outside}
    sides = [Z.is_outside((x, y), zone) for _f, x, y in pts]
    cross, d = crossing(sides, tuple(c["dirs"]))
    launched = None
    if cross is None:
        one_side = not any(a != b for a, b in zip(sides, sides[1:]))
        launched = _launch_cross(pts, zone, c, tol) if one_side else None
        if launched is None:
            return False, ("no_crossing" if one_side else "wrong_direction"), m
    if launched:                                                 # let go above the line (a high gate): see _launch_cross
        k, lx, ly, d = launched
        m["dir"], m["launched"], m["crossing_xy"] = d, k, [round(lx), round(ly)]
    else:
        m["dir"] = d
        m["crossing_xy"] = [round((pts[cross - 1][1] + pts[cross][1]) / 2), round((pts[cross - 1][2] + pts[cross][2]) / 2)]
        # really over the line: seen on both sides, not one spot jittering on the line (grass at the wall foot)
        before = sides[cross - 1]
        nb = sum(1 for s in sides[:cross] if s == before)
        na = sum(1 for s in sides[cross:] if s != before)
        if nb < c["min_side_points"] or na < c["min_side_points"]:
            cx0, cy0 = m["crossing_xy"]
            deep = lambda part: max([math.hypot(x - cx0, y - cy0) for _f, x, y in part] or [0])
            if not (c.get("one_side_deep_px") and min(nb, na) >= 1 and
                    ((nb >= c["one_side_min_points"] and deep(pts[:cross]) >= c["one_side_deep_px"]) or
                     (na >= c["one_side_min_points"] and deep(pts[cross:]) >= c["one_side_deep_px"]))):
                return False, "on_the_line", m
            m["one_side"] = True                                 # (6 Dec 2026) judged strictly: see one_side_deep_px
    steps = [math.hypot(pts[i][1] - pts[i - 1][1], pts[i][2] - pts[i - 1][2]) / max(1, pts[i][0] - pts[i - 1][0])
             for i in range(1, n)]
    # a thrown object moves on EVERY frame: a track standing still from one frame to the next is a flickering spot
    # (grass at the wall foot) that happened to line up (28 Nov 2026, Jetson: two 5-point "throws" with repeated points)
    stalls = sum(1 for i in range(1, n) if pts[i][0] - pts[i - 1][0] == 1 and
                 math.hypot(pts[i][1] - pts[i - 1][1], pts[i][2] - pts[i - 1][2]) < c["stall_px"])
    m["stalls"] = stalls
    if stalls > c["max_stalls"]:
        return False, "stalled", m
    raw = sorted(steps)[len(steps) // 2]
    speed = raw * c.get("speed_scale", 1.0)                         # px / frame at TUNED_FPS (see speed_scale)
    m["speed_px_f"] = round(speed, 1)
    m["speed_raw_px_f"] = round(raw, 1)
    length = max(math.hypot(x - pts[0][1], y - pts[0][2]) for _f, x, y in pts)   # farthest from its start (a ball
                                                                     # thrown up falls back near it: 5 Dec 2026)
    m["path_px"] = round(length)
    if length < c["min_path_px"]:
        return False, "no_travel", m
    if speed < c["min_speed_px_per_frame"]:
        return False, "slow", m
    fr = [f for f, _x, _y in pts]
    xs = [x for _f, x, _y in pts]
    ys = [y for _f, _x, y in pts]
    # no reversal: the direction of travel (x and y separately, ignoring tiny steps) changes sign at most once in y
    # (up then down: a lob) and never in x
    # tiny steps = a few px, or (5 Dec 2026) under 15 % of the median speed: a 2 px sideways wobble of a ball rising 45
    # px a frame from the hand is no reversal (the user's throw out over the main gate, recording 20261205-162656)
    tiny = max(1.5, 0.15 * raw)
    dx = [b - a for a, b in zip(xs, xs[1:]) if abs(b - a) > tiny]
    dy = [b - a for a, b in zip(ys, ys[1:]) if abs(b - a) > tiny]
    flips = lambda d: sum(1 for a, b in zip(d, d[1:]) if (a > 0) != (b > 0))
    m["x_flips"], m["y_flips"] = flips(dx), flips(dy)
    if (m["x_flips"] > 0 or m["y_flips"] > 1) and n >= c["trim_from_points"][0]:
        # (5 Dec 2026) one wrong spot picked up where the object passed a white pillar (no contrast for two frames) made
        # a clean throw over the pillar a "zigzag" (recording 20261205-161007): set aside the one point that fixes it,
        # as the fit below may (trim_from_points)
        for j in range(1, n - 1):
            xs2, ys2 = xs[:j] + xs[j + 1:], ys[:j] + ys[j + 1:]
            dx2 = [b - a for a, b in zip(xs2, xs2[1:]) if abs(b - a) > tiny]
            dy2 = [b - a for a, b in zip(ys2, ys2[1:]) if abs(b - a) > tiny]
            if flips(dx2) == 0 and flips(dy2) <= 1:
                pts = pts[:j] + pts[j + 1:]
                n, xs, ys, fr = len(pts), xs2, ys2, [f for f, _x, _y in pts]
                m.update(x_flips=0, y_flips=flips(dy2), zigzag_dropped=1)
                break
    if m["x_flips"] > 0 or m["y_flips"] > 1:
        return False, "zigzag", m
    if m.get("one_side") and (m["y_flips"] > 0 or speed < c["one_side_min_speed"]):
        return False, "on_the_line", m
    if m.get("short"):                                           # a short track: no reversal at all, even steps
        if m["y_flips"] > 0 or min(steps) <= 0 or max(steps) / min(steps) > c["short_max_step_ratio"]:
            return False, "short_rough", m
    cx, rx = _fit(fr, xs, c["x_degree"])
    cy2, ry2 = _fit(fr, ys, 2)
    cy1, ry1 = _fit(fr, ys, 1)
    m["fit_rms"], m["fit_tol"] = round(max(rx, ry2), 2), round(tol, 2)
    if cy2 is not None and rx <= tol and ry2 <= tol and cy2[0] > -0.05:
        m["curve"] = "parabola" if cy2[0] > 0.05 else "line"
        return True, "throw", m
    if c["accept_straight_line"] and rx <= tol and ry1 <= tol:
        m["curve"], m["fit_rms"] = "line", round(max(rx, ry1), 2)
        return True, "throw", m
    a, b = c["trim_from_points"]
    k = 2 if n >= b else 1 if n >= a else 0
    for kk in range(1, k + 1):                                   # the fewest points set aside that make it fit
        t = _trimmed_fit(fr, xs, ys, kk, c["min_fit_points"], c["x_degree"])
        if t is None:
            break
        tcx, trx = _fit(t[0], t[1], c["x_degree"])
        tcy2, try2 = _fit(t[0], t[2], 2)
        tcy1, try1 = _fit(t[0], t[2], 1)
        if tcy2 is not None and trx <= tol and try2 <= tol and tcy2[0] > -0.05:
            m.update(curve="parabola" if tcy2[0] > 0.05 else "line", fit_rms=round(max(trx, try2), 2), trimmed=kk)
            return True, "throw", m
        if c["accept_straight_line"] and trx <= tol and try1 <= tol:
            m.update(curve="line", fit_rms=round(max(trx, try1), 2), trimmed=kk)
            return True, "throw", m
    return False, ("against_gravity" if cy2 is not None and cy2[0] <= -0.05 and ry2 <= tol else "bad_fit"), m


class ThrowDetector:
    def __init__(self, zone, cfg=None, frame=(1920, 1080), camera: str = ""):
        import cv2
        import numpy as np
        self.cv2, self.np = cv2, np
        self.c = {**DEFAULTS, **(cfg or {})}
        if camera not in (self.c.get("clutter_big_cams") or ()):          # F10 only on its cameras (the old rule elsewhere)
            self.c.update(clutter_keep_big=0, clutter_ok_area=0)
        self.camera = camera
        self.frame = frame
        W, H = frame
        bands = Z.regions(zone or {}, "band")
        # every perimeter line with its outside side, in pixels (4 Dec 2026: several walls in one picture — a track is
        # judged against the line nearest to it; one line: that line, as before)
        self.perims = [([(p[0] * W, p[1] * H) for p in q["points"]], (q["outside"][0] * W, q["outside"][1] * H))
                       for q in Z.perimeters(zone) if q["outside"]]
        self.ok = bool(bands and self.perims)
        self.line, self.outside = self.perims[0] if self.perims else ([], None)
        if not self.ok:
            self.box = None
            return
        pts = [(p[0] * W, p[1] * H) for b in bands for p in b["points"]]
        x0, y0 = max(0, int(min(p[0] for p in pts))), max(0, int(min(p[1] for p in pts)))
        x1, y1 = min(W, int(math.ceil(max(p[0] for p in pts)))), min(H, int(math.ceil(max(p[1] for p in pts))))
        self.box = (x0, y0, x1, y1)                                    # what the pipeline crops (streammux pixels)
        self.mask = np.zeros((y1 - y0, x1 - x0), np.uint8)
        for b in bands:
            cv2.fillPoly(self.mask, [np.array([(p[0] * W - x0, p[1] * H - y0) for p in b["points"]], np.int32)], 255)
        for r in Z.regions(zone or {}, "ignore"):                      # no-detection regions: no motion looked at there
            cv2.fillPoly(self.mask, [np.array([(p[0] * W - x0, p[1] * H - y0) for p in r["points"]], np.int32)], 0)
        self.mask_px = max(1, int(cv2.countNonZero(self.mask)))
        self.mog = cv2.createBackgroundSubtractorMOG2(history=self.c["history"], varThreshold=self.c["var_threshold"],
                                                      detectShadows=False)
        if self.c.get("var_init"):
            self.mog.setVarInit(float(self.c["var_init"]))
        self.k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        self.tracks, self.next_id, self.n = [], 1, 0
        self.recent = deque(maxlen=self.c["keep_frames"])                   # (frame_no, crop, colour) for the pictures
        self.veh_hist = deque()                                             # (t, vehicle boxes): parked or moving
        self.stats = Counter()
        self.ms = deque(maxlen=300)
        self.debug = [] if self.c.get("debug") else None

    # ── spots ─────────────────────────────────────────────────────────────────────────────────────────────
    def _spots(self, crop, persons, vehicles=()):
        cv2, np = self.cv2, self.np
        fg = self.mog.apply(crop)
        fg = cv2.bitwise_and(fg, self.mask)
        if self.n <= self.c["warmup"]:
            return None
        frac = cv2.countNonZero(fg) / self.mask_px
        if frac > self.c["scene_change_frac"]:
            self.stats["scene_change_frames"] += 1
            return None
        fg = cv2.medianBlur(fg, 3)
        fg = cv2.morphologyEx(cv2.morphologyEx(fg, cv2.MORPH_OPEN, self.k), cv2.MORPH_CLOSE, self.k)
        nlab, _lab, st, cent = cv2.connectedComponentsWithStats(fg)
        x0, y0 = self.box[0], self.box[1]
        lo, hi = self.c["blob_area_px"]
        m = float(self.c.get("vehicle_margin", 0))
        wide = [(v[0] - m * v[2], v[1] - m * v[3], v[2] * (1 + 2 * m), v[3] * (1 + 2 * m)) for v in (vehicles or ())]
        spots = []
        for j in range(1, nlab):
            a = int(st[j, cv2.CC_STAT_AREA])
            if not lo <= a <= hi:
                continue
            bx, by, bw, bh = st[j, 0] + x0, st[j, 1] + y0, st[j, 2], st[j, 3]
            if persons and any(self._ioa((bx, by, bw, bh), p) > self.c["person_ioa"] for p in persons):
                self.stats["spots_on_person"] += 1
                continue
            if wide and any(self._ioa((bx, by, bw, bh), v) > self.c["vehicle_ioa"] for v in wide):
                self.stats["spots_on_vehicle"] += 1
                continue
            spots.append((float(cent[j][0] + x0), float(cent[j][1] + y0), a))
        self.cluttered = len(spots) > self.c["max_spots"]
        if self.cluttered:                                           # grass in a storm: keep the smallest (a thrown
            self.stats["frames_too_many_spots"] += 1                 # object is small), never thousands of tracks
            by_size = sorted(spots, key=lambda s: s[2])
            keep = by_size[: self.c["max_spots"]]
            nb = int(self.c.get("clutter_keep_big") or 0)
            if nb > 0:                                               # F10: a big thrown packet is not dropped
                big = [s for s in by_size[self.c["max_spots"]:] if s[2] >= self.c["clutter_big_area"]]
                keep += big[-nb:]
            spots = keep
        return spots

    def _moving(self, t, vehicles):
        """(6 Dec 2026) the vehicles that are not parked: a box overlapping one of parked_s .. parked_s + 2 s ago is
        parked and hides nothing (a throw passing in front of a parked motorbike was lost)"""
        vs, keep, ps = list(vehicles), getattr(self, "veh_hist", None), float(self.c.get("parked_s") or 0)
        if keep is None or ps <= 0:
            return vs
        keep.append((t, vs))
        while keep and t - keep[0][0] > ps + 2.0:
            keep.popleft()
        if not vs:
            return vs
        old = [b for tt, bs in keep if t - tt >= ps for b in bs]
        moving = [v for v in vs if not any(self._iou(v, o) >= self.c["parked_iou"] for o in old)]
        if len(moving) < len(vs):
            self.stats["parked_vehicles"] += len(vs) - len(moving)
        return moving

    @staticmethod
    def _iou(a, b):
        """intersection over union of two (x, y, w, h) boxes"""
        ix = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
        iy = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
        i = ix * iy
        return i / max(1e-6, a[2] * a[3] + b[2] * b[3] - i)

    @staticmethod
    def _ioa(a, b):
        """intersection over a's area (a = spot box, b = person / vehicle box)"""
        ix = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
        iy = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
        return ix * iy / max(1, a[2] * a[3])

    # ── tracks ────────────────────────────────────────────────────────────────────────────────────────────
    def set_fps(self, fps):
        """the frames per second that frame numbers count (the camera's): speeds are judged at TUNED_FPS"""
        if fps and fps > 2:
            self.c["speed_scale"] = round(min(2.0, max(0.4, fps / TUNED_FPS)), 3)

    def rewarm(self):
        """the camera (re)connected: learn the background again before anything counts (called from any thread)"""
        self.rewarm_asked = True

    def feed(self, frame_no: int, t: float, crop, persons=None, colour=None, vehicles=None):
        if not self.ok:
            return []
        if getattr(self, "rewarm_asked", False):
            self.rewarm_asked = False
            self.n, self.tracks = 0, []
            self.stats["rewarms"] += 1
        t0 = time.perf_counter()
        self.n += 1
        self.recent.append((frame_no, crop, colour))
        spots = self._spots(crop, persons or [], self._moving(t, vehicles or []))
        events = []
        if spots is not None:
            events = self._track(frame_no, t, spots)
        self.ms.append((time.perf_counter() - t0) * 1000)
        return events

    def _predict(self, tr, frame_no):
        """constant velocity from the last (up to) 3 steps; the gate grows with the frames missed"""
        (f1, x1, y1), k = tr["pts"][-1], frame_no - tr["pts"][-1][0]
        if len(tr["pts"]) < 2:
            return x1, y1, self.c["max_step_px"] * k
        f0, x0, y0 = tr["pts"][-min(4, len(tr["pts"]))]
        d = max(1, f1 - f0)
        return x1 + (x1 - x0) / d * k, y1 + (y1 - y0) / d * k, self.c["gate_px"] * (1 + 0.5 * (k - 1))

    def _track(self, frame_no, t, spots):
        pairs = []
        for i, tr in enumerate(self.tracks):
            if frame_no - tr["pts"][-1][0] > self.c["max_gap_frames"]:
                continue                                              # frames skipped for too long: not continued
            px, py, gate = self._predict(tr, frame_no)
            for j, (x, y, _a) in enumerate(spots):
                d = math.hypot(x - px, y - py)
                if d <= gate:
                    pairs.append((d, i, j))
        used_t, used_s = set(), set()
        for d, i, j in sorted(pairs):                                 # greedy nearest neighbour
            if i in used_t or j in used_s:
                continue
            used_t.add(i); used_s.add(j)
            x, y, a = spots[j]
            self.tracks[i]["pts"].append((frame_no, x, y)); self.tracks[i]["area"].append(a)
            self.tracks[i]["noisy"] += int(getattr(self, "cluttered", False))
            self.tracks[i]["t"].append(t); self.tracks[i]["missed"] = 0
        events, keep = [], []
        for i, tr in enumerate(self.tracks):
            if i not in used_t:
                tr["missed"] += 1
            # a track with one point has no speed: no gap allowed; stationary flicker (grass) is let go early
            ended = tr["missed"] > (self.c["max_missed_frames"] if len(tr["pts"]) >= 2 else 0)
            if not ended and not tr["decided"] and len(tr["pts"]) >= self.c["stationary_after"]:
                _a, xa, ya = tr["pts"][0]
                if max(math.hypot(x - xa, y - ya) for _f, x, y in tr["pts"]) < self.c["min_path_px"]:
                    tr["decided"] = True
                    self.stats["stationary"] += 1
                    ended = True
            if not tr["decided"] and (ended or self._crossed_enough(tr)):
                ev = self._decide(tr)
                if ev:
                    events.append(ev)
            if not ended:
                keep.append(tr)
        for j, (x, y, a) in enumerate(spots):                          # unmatched spots start tracks
            if j not in used_s and len(keep) < self.c["max_tracks"]:
                keep.append({"id": self.next_id, "pts": [(frame_no, x, y)], "area": [a], "t": [t], "missed": 0, "decided": False,
                             "noisy": int(getattr(self, "cluttered", False))})
                self.next_id += 1
        self.tracks = keep
        return events

    def _wall(self, pts):
        """(line, outside) in pixels that a track [(frame, x, y)] is judged against: the perimeter line nearest to it"""
        if len(self.perims) <= 1:
            return self.line, self.outside
        return min(self.perims, key=lambda q: sum(min(_seg_dist(x, y, q[0][i], q[0][i + 1]) for i in range(len(q[0]) - 1))
                                                  for _f, x, y in pts))

    def _crossed_enough(self, tr):
        """early decision: crossed already and min_track_points since the crossing"""
        if len(tr["pts"]) < 2 * self.c["min_track_points"] - 1:
            return False
        line, out = self._wall(tr["pts"])
        zone = {"line": line, "outside": out}
        cross, _d = crossing([Z.is_outside((x, y), zone) for _f, x, y in tr["pts"]], tuple(self.c["dirs"]))
        return cross is not None and len(tr["pts"]) - cross >= self.c["min_track_points"]

    def _decide(self, tr):
        tr["decided"] = True
        if len(tr["pts"]) < 2:
            self.stats["single_spots"] += 1
            return None
        ok, reason, m = path_test(tr["pts"], *self._wall(tr["pts"]), self.c, tr["area"])
        if ok and tr.get("noisy", 0) > self.c["clutter_frac"] * len(tr["pts"]) and not self._clean_big(tr, m):
            ok, reason = False, "clutter"                            # mostly from cluttered frames (too many spots:
                                                                     # grass in a gust) — chance, not a throw
        self.stats[reason] += 1
        if self.debug is not None and len(tr["pts"]) >= 3:            # replay --debug: every decided track, and why
            self.debug.append({"reason": reason, **m, "track": [[f, round(x), round(y)] for f, x, y in tr["pts"]],
                               "area": tr["area"]})
        if not ok:
            return None
        return {"type": "throw", "camera": self.camera, "track_id": tr["id"], "frame": tr["pts"][-1][0],
                "t_start": tr["t"][0], "t_end": tr["t"][-1],
                "track": [[f, round(x, 1), round(y, 1)] for f, x, y in tr["pts"]],
                "area_px": sorted(tr["area"])[len(tr["area"]) // 2], **m,
                "direction": [round(tr["pts"][-1][1] - tr["pts"][0][1]), round(tr["pts"][-1][2] - tr["pts"][0][2])]}

    def _clean_big(self, tr, m):
        """F10: a big, fast, clean arc is a thrown thing even in a frame full of leaves"""
        c, ar = self.c, sorted(tr["area"])
        return (bool(c.get("clutter_ok_area")) and ar[len(ar) // 2] >= c["clutter_ok_area"]
                and m.get("speed_px_f", 0) >= c["clutter_ok_speed"] and len(tr["pts"]) >= c["clutter_ok_points"]
                and m.get("curve") == "parabola" and m.get("fit_rms", 99) <= c["clutter_ok_rms"])

    # ── review picture: 3 crops around the track (t-1, t, t+1 at the crossing) + the band with the track ─────────
    def review_image(self, ev):
        cv2, np = self.cv2, self.np
        frames = {f: g for f, g, _c in self.recent}
        cx, cy = ev["crossing_xy"]
        s = self.c["crop_px"]
        x0, y0 = self.box[0], self.box[1]
        fno = self._crossing_point(ev)[0]
        tiles = []
        for f in (fno - 1, fno, fno + 1):
            g = frames.get(f)
            tile = np.zeros((s, s), np.uint8)
            if g is not None:
                lx, ly = int(cx - x0 - s // 2), int(cy - y0 - s // 2)
                lx, ly = max(0, min(lx, g.shape[1] - s)), max(0, min(ly, g.shape[0] - s))
                part = g[ly:ly + s, lx:lx + s]
                tile[:part.shape[0], :part.shape[1]] = part
            tiles.append(cv2.resize(tile, (s * 2, s * 2), interpolation=cv2.INTER_NEAREST))
        top = np.hstack(tiles)
        last = frames.get(ev["track"][-1][0])
        band = cv2.cvtColor(last if last is not None else np.zeros((self.box[3] - y0, self.box[2] - x0), np.uint8), cv2.COLOR_GRAY2BGR)
        pts = np.array([(int(x - x0), int(y - y0)) for _f, x, y in ev["track"]], np.int32)
        cv2.polylines(band, [pts], False, (0, 0, 255), 2, cv2.LINE_AA)
        for p in pts:
            cv2.circle(band, tuple(int(v) for v in p), 3, (0, 255, 255), -1)
        ln = np.array([(int(x - x0), int(y - y0)) for x, y in self._wall([tuple(p) for p in ev["track"]])[0]], np.int32)
        cv2.polylines(band, [ln], False, (0, 200, 255), 1, cv2.LINE_AA)
        w = top.shape[1]
        band = cv2.resize(band, (w, max(1, int(band.shape[0] * w / band.shape[1]))))
        return np.vstack([cv2.cvtColor(top, cv2.COLOR_GRAY2BGR), band])

    def _crossing_point(self, ev):
        """(frame, x, y) of the track's first point on the other side of the line: the object over the wall, in the air"""
        line, out = self._wall([tuple(p) for p in ev["track"]])
        zone = {"line": line, "outside": out}
        first = Z.is_outside(tuple(ev["track"][0][1:]), zone)
        return next(((f, x, y) for f, x, y in ev["track"] if Z.is_outside((x, y), zone) != first), tuple(ev["track"][-1]))

    def alert_image(self, ev, full, label: str = ""):
        """the alert's picture (30 Nov 2026, the user): the camera's whole frame in colour (`full`, BGR, taken just after
        the throw) with the object IN THE AIR — a round patch of the crossing frame's own colour band copy put back where
        the object was, a ring around it — and its whole path (red, a dot a frame); no wall line (5 Dec 2026). Only drawing: no
        detection, a few ms once per throw. No colour copy of the crossing frame kept → the ring + path on the frame."""
        cv2, np = self.cv2, self.np
        img = np.ascontiguousarray(full[:, :, :3]).copy()
        H, W = img.shape[:2]
        sx, sy = W / self.frame[0], H / self.frame[1]
        P = lambda x, y: (int(round(x * sx)), int(round(y * sy)))
        f, ox, oy = self._crossing_point(ev)
        cx, cy = P(ox, oy)
        r = int(min(60, max(18, 2.5 * math.sqrt(max(1, ev.get("area_px") or 1)))) * min(sx, sy)) or 1
        col = next((c for fr, _g, c in self.recent if fr == f), None)
        if col is not None and col.ndim == 3 and col.shape[2] in (3, 4):
            R = r + 14                                                   # the patch: a little wider than the ring
            x0, y0 = self.box[0], self.box[1]
            rx, ry = int(round(R / sx)), int(round(R / sy))              # the patch in the crop's own pixels
            lx, ly = int(round(ox)) - x0 - rx, int(round(oy)) - y0 - ry
            a, b = max(0, lx), max(0, ly)
            part = col[b:ly + 2 * ry + 1, a:lx + 2 * rx + 1]
            if part.size:
                part = cv2.cvtColor(part, cv2.COLOR_RGBA2BGR) if part.shape[2] == 4 else part
                if (sx, sy) != (1, 1):
                    part = cv2.resize(part, (max(1, round(part.shape[1] * sx)), max(1, round(part.shape[0] * sy))),
                                      interpolation=cv2.INTER_AREA)
                px, py = P(x0 + a, y0 + b)                               # where the part goes in the picture
                w, h = min(part.shape[1], W - px), min(part.shape[0], H - py)
                if w > 0 and h > 0 and px >= 0 and py >= 0:
                    m = np.zeros((h, w), np.uint8)
                    cv2.circle(m, (cx - px, cy - py), R, 255, -1)
                    roi = img[py:py + h, px:px + w]
                    roi[m > 0] = part[:h, :w][m > 0]
        clean = img.copy()                                               # (the object, before the path is drawn on it)
        # (5 Dec 2026, the user) no perimeter line on the alert picture: the raw frame + the throw's path + the ring only
        pts = np.array([P(x, y) for _f, x, y in ev["track"]], np.int32)
        cv2.polylines(img, [pts], False, (0, 0, 0), 6, cv2.LINE_AA)
        cv2.polylines(img, [pts], False, (0, 0, 255), 3, cv2.LINE_AA)
        for p in pts:
            cv2.circle(img, (int(p[0]), int(p[1])), 4, (0, 255, 255), -1, cv2.LINE_AA)
        inner = np.zeros((H, W), np.uint8)
        cv2.circle(inner, (cx, cy), max(1, r - 4), 255, -1)
        img[inner > 0] = clean[inner > 0]                                # nothing drawn over the object itself
        cv2.circle(img, (cx, cy), r, (0, 0, 0), 7, cv2.LINE_AA)
        cv2.circle(img, (cx, cy), r, (0, 255, 255), 3, cv2.LINE_AA)
        if label:
            fs = max(0.6, 1.1 * min(sx, sy))
            cv2.putText(img, label, (int(20 * sx), int(48 * sy)), cv2.FONT_HERSHEY_SIMPLEX, fs, (0, 0, 0), 6, cv2.LINE_AA)
            cv2.putText(img, label, (int(20 * sx), int(48 * sy)), cv2.FONT_HERSHEY_SIMPLEX, fs, (255, 255, 255), 2, cv2.LINE_AA)
        return img

    def summary(self):
        ms = sorted(self.ms)
        return {"frames": self.n, "ms_median": round(ms[len(ms) // 2], 2) if ms else None,
                "ms_p95": round(ms[int(len(ms) * 0.95)], 2) if ms else None, "tracks_open": len(self.tracks),
                **{k: v for k, v in self.stats.items()}}


# ── strong throw (5 Dec 2026, the user: "0 false alarms") ─────────────────────────────────────────────────────────
# path_test accepts any clean path over the line; on the site that let ~260 paths an evening through (a shadow / light
# edge sliding along the road to the right gate leaf, a rider's head over the gate top, glare) and only the thrower test
# stood between them and an alert — a passer-by made each an alert. Every real test throw of the day (15 of them, a ball /
# bottle) was: ≥ 31 px a frame, ≥ 75 px big, fit ≤ 3.2 px, path ≥ 140 px, a gravity arc; of the 264 evening paths only 3
# were all of that. A path over a STEEP piece of line (the right gate leaf seen end-on) must also rise or fall: a thing
# sliding sideways at road height (shadow, headlight, vehicle edge) crosses such a line square, a thrown object goes up /
# down. The live pipeline alerts only strong throws; the weak ones are logged (events.jsonl "weak") for review.
STRONG = {"min_speed": 30.0, "min_area": 40, "max_rms": 3.5, "min_path": 130, "parabola": True,
          "steep_deg": 65.0, "steep_min_rise": 40,
          "long_points": 10, "long_min_speed": 20.0, "long_max_rms": 2.0,
          "short_min_speed": 35.0, "short_min_area": 60, "short_min_path": 100,
          "big_min_area": 90, "big_min_speed": 40.0, "big_min_path": 150, "big_rms_per_path": 0.025,
          "clean_min_area": 15, "clean_min_speed": 45.0, "clean_min_path": 150, "clean_max_rms": 1.5,
          "fall_min_area": 90, "fall_min_speed": 50.0, "fall_min_path": 150,
          "along_deg": 30.0, "drop_max_side": 0.08, "drop_min_points": 4}
# drop (F9, 6 Dec 2026, road-side 14:08:28 false alert "thrown out": something fell straight down the wall's outer face
# — 7 px sideways in a 197 px drop, past a steep stretch of the line): a camera that looks ALONG its wall (the whole
# perimeter line drawn >= along_deg from level, the road-side camera ~47°) sees a throw over the wall move SIDEWAYS
# (across the wall); a straight drop is a thing falling (tree, wall top), not a throw. A camera facing its wall/gate
# (gate camera, line ~2°) sees real throws come straight down, so it is never checked. On all 1208 logged throws only
# two strong ones change: 14:08:28 and road 5 Dec 17:45:05 (never alerted); no real throw.
# big_* (F3, 6 Dec 2026, the user's recordings 20261206-121319 / -121656: real throws at 12:13:38 and 12:19:04 measured
# fit 5.07 / 4.97 px live — frames dropped make a real arc look bumpy — "weak_rough"): a BIG (>= big_min_area), fast,
# long track may be as rough as big_rms_per_path of its path. Checked on all 1058 logged throws: only the user's throws
# change; night glare (road 5 Dec 21:27), a night speck (gate 6 Dec 01:35) and leaves (road 5 Dec 10:33) were 40–71 px.
# clean_* (F5, same day, 12:13:47: a real ball thrown out far away, 38 px, fit 1.02 → "weak_small"): a small spot is
# strong when its arc is very clean, fast and long (pillar specks are slow / short / rough).
# long_min_speed 25 → 20 (7 Dec 2026, the user's throw IN at 14:27:42 from behind the left wall: 10 points, fit 1.94,
# 24.9 px/f at 18 fps → "weak_slow"): on all 1977 logged tracks (6–7 Dec) only 2 more pass — a real ball (road 6 Dec
# 17:12:53, missed then) and a night insect (road 6 Dec 21:44, outside the 07–18 throw-alert hours).
# long_* (6 Dec 2026, the user's recording 20261206-112714: a real throw IN over the right gate, 17 points, a clean arc
# (fit 1.57 px), measured 28.7 px/frame live → "weak_slow"): a LONG clean arc (>= long_points points, parabola, fit <=
# long_max_rms) is strong from long_min_speed. Every slow false track of 6 Dec was 12–25 px/frame and short or rough.
# short_* (6 Dec 2026, see throw.DEFAULTS short_points): a 4-point track is strong only when fast, big and long.
# fall_* (F7, 6 Dec 2026, the user's recording 20261206-132916: a real throw IN at 13:31:07, a big object (98 px) seen
# only falling steeply past the pillar for 4 frames — a falling stretch is a straight line, "weak_straight"): a BIG,
# fast, long track that goes DOWN at every step is strong without an arc. Checked on all 1184 logged throws (5–6 Dec):
# only 4 more pass, all dark objects falling past the gate pillar (09:12:41 twice, 12:11:41, 13:31:08); a bird or a
# leaf is small, slow or not falling all the way.


def straight_drop(track, wall, c) -> bool:
    """F9: the track falls at every step with almost no sideways motion, and the wall line (first → last point, pixels)
    runs >= along_deg from level (the camera looks along the wall)"""
    if not wall or not track or len(track) < c["drop_min_points"]:
        return False
    (ax, ay), (bx, by) = wall
    if math.degrees(math.atan2(abs(by - ay), abs(bx - ax) or 1e-9)) < c["along_deg"]:
        return False
    xs, ys = [p[1] for p in track], [p[2] for p in track]
    drop = ys[-1] - ys[0]
    return drop > 0 and all(b > a for a, b in zip(ys, ys[1:])) and max(xs) - min(xs) <= c["drop_max_side"] * drop


def strong_throw(ev, seg=None, cfg=None, wall=None):
    """ev = a decided throw (ThrowDetector), seg = ((x, y), (x, y)) the perimeter segment it crossed, wall = the whole
    perimeter line's first → last point, both in the track's pixels → None (strong: may alert) or the reason it is weak"""
    c = {**STRONG, **(cfg or {})}
    long_clean = (ev.get("points", 0) >= c["long_points"] and ev.get("curve") == "parabola"
                  and ev.get("fit_rms", 99) <= c["long_max_rms"])
    if ev.get("speed_px_f", 0) < (c["long_min_speed"] if long_clean else c["min_speed"]):
        return "weak_slow"
    if ev.get("short"):
        if ev.get("speed_px_f", 0) < c["short_min_speed"]:
            return "weak_slow"
        if ev.get("area_px", 0) < c["short_min_area"]:
            return "weak_small"
        if ev.get("path_px", 0) < c["short_min_path"]:
            return "weak_short"
        c = {**c, "min_path": c["short_min_path"]}
    sp, path, fit, area = ev.get("speed_px_f", 0), ev.get("path_px", 0), ev.get("fit_rms", 99), ev.get("area_px", 0)
    if area < c["min_area"] and not (not ev.get("short") and area >= c["clean_min_area"] and sp >= c["clean_min_speed"]
                                     and path >= c["clean_min_path"] and fit <= c["clean_max_rms"]
                                     and ev.get("curve") == "parabola"):
        return "weak_small"
    if fit > c["max_rms"] and not (area >= c["big_min_area"] and sp >= c["big_min_speed"] and path >= c["big_min_path"]
                                   and fit <= c["big_rms_per_path"] * path):
        return "weak_rough"
    if ev.get("path_px", 0) < c["min_path"]:
        return "weak_short"
    if c["parabola"] and ev.get("curve") != "parabola":
        ys = [p[2] for p in ev.get("track") or []]
        falling = len(ys) >= 3 and all(b > a for a, b in zip(ys, ys[1:]))
        if not (falling and area >= c["fall_min_area"] and sp >= c["fall_min_speed"] and path >= c["fall_min_path"]):
            return "weak_straight"
    ys = [p[2] for p in ev.get("track") or []]
    if seg is not None and ys:
        (ax, ay), (bx, by) = seg
        if math.degrees(math.atan2(abs(by - ay), abs(bx - ax))) >= c["steep_deg"] and max(ys) - min(ys) < c["steep_min_rise"]:
            return "weak_flat"
    if straight_drop(ev.get("track"), wall, c):
        return "weak_drop"
    return None


if __name__ == "__main__":                                              # python3 throw.py: self-test
    import random
    line, out = [(0, 500), (1920, 500)], (960, 200)                    # outside = above the line (the far side)
    arc = lambda: [(f, 600 + 18 * f, 420 - 20 * f + 2 * f * f) for f in range(0, 18)]   # up, over the top, down: a lob
    ok, reason, m = path_test(arc(), line, out)
    assert ok and m["curve"] == "parabola" and m["crossing_xy"][1] > 450, (reason, m)
    ok, reason, m = path_test([(f, 300 + 25 * f, 420 + 12 * f) for f in range(10)], line, out)       # straight throw
    assert ok and m["curve"] == "line", (reason, m)
    # strong throw: the user's ball over the gate (16:47:18) vs the evening's shadow at the right leaf (17:54:55)
    ball = {"speed_px_f": 45.0, "area_px": 94, "fit_rms": 0.88, "path_px": 171, "curve": "parabola",
            "track": [[0, 303, 500], [1, 303, 545], [2, 303, 597], [3, 303, 640], [4, 303, 670]]}
    assert strong_throw(ball, ((114, 615), (904, 585))) is None
    shadow = {"speed_px_f": 41.3, "area_px": 95, "fit_rms": 2.53, "path_px": 259, "curve": "parabola",
              "track": [[0, 1283, 667], [1, 1239, 667], [2, 1198, 666], [3, 1158, 666], [4, 1116, 665], [5, 1079, 664], [6, 1025, 679]]}
    assert strong_throw(shadow, ((1034, 661), (1092, 999))) == "weak_flat"
    assert strong_throw(shadow, ((114, 615), (904, 585))) is None                               # a flat line: no rise needed
    assert strong_throw({**ball, "speed_px_f": 14.0}) == "weak_slow" and strong_throw({**ball, "area_px": 11}) == "weak_small"
    assert strong_throw({**ball, "curve": "line"}) == "weak_straight" and strong_throw({**ball, "fit_rms": 4.5}) == "weak_rough"
    drop = {"speed_px_f": 48.5, "area_px": 26, "fit_rms": 1.24, "path_px": 198, "curve": "parabola", "points": 5,  # F9: 14:08:28
            "track": [[4900, 1822.0, 385.0], [4901, 1822.5, 432.0], [4902, 1826.3, 478.0], [4903, 1828.7, 526.4], [4904, 1829.5, 582.5]]}
    road, gate = ((1493, 143), (1907, 582)), ((114, 615), (1092, 590))
    assert strong_throw({**drop, "area_px": 60}, ((1730, 371), (1907, 582)), wall=road) == "weak_drop"
    assert strong_throw({**drop, "area_px": 60}, ((1730, 371), (1907, 582)), wall=gate) is None   # a camera facing its wall
    assert strong_throw({**drop, "area_px": 60}, ((1730, 371), (1907, 582))) is None                 # no wall given: as before
    side = {**drop, "area_px": 60, "track": [[0, 1900, 385], [1, 1870, 432], [2, 1845, 478], [3, 1822, 526], [4, 1800, 582]]}
    assert strong_throw(side, ((1730, 371), (1907, 582)), wall=road) is None                         # sideways: a throw
    assert strong_throw(ball, ((114, 615), (904, 585)), wall=gate) is None
    fall = {"speed_px_f": 63.9, "area_px": 98, "fit_rms": 2.99, "path_px": 184, "curve": "line", "points": 4,  # F7: 13:31:07
            "track": [[0, 1016, 570], [1, 983, 625], [2, 950, 683], [3, 921, 729]]}
    assert strong_throw(fall) is None and strong_throw({**fall, "area_px": 60}) == "weak_straight"
    assert strong_throw({**fall, "track": [[0, 921, 729], [1, 950, 683], [2, 983, 625], [3, 1016, 570]]}) == "weak_straight"
    zig = [(f, 900 + (12 if f % 2 else -12) + 3 * f, 430 + 15 * f) for f in range(10)]           # insect / bird
    assert path_test(zig, line, out)[1] == "zigzag"
    assert path_test([(f, 900 + 2 * f, 470 + 2 * f) for f in range(20)], line, out)[1] == "slow"  # drifting leaf
    assert path_test([(f, 700 + 20 * f, 380 + 0 * f) for f in range(8)], line, out)[1] == "no_crossing"   # along the top
    out_throw = [(f, 600 + 18 * f, 600 - 20 * f + 0.8 * f * f) for f in range(12)]             # thrown OUT (up over the wall)
    ok, reason, m = path_test(out_throw, line, out)
    assert ok and m["dir"] == "out", (reason, m)
    assert path_test(arc(), line, out)[2]["dir"] == "in"
    assert path_test(out_throw, line, out, {"dirs": ("in",)})[1] == "wrong_direction"            # a camera watching "in" only
    assert path_test(arc(), line, out, {"dirs": ("out",)})[1] == "wrong_direction"
    st = [(0, 876, 692), (1, 908, 684.5), (2, 938.7, 674.9), (3, 938.7, 674.9), (4, 943, 664), (5, 970, 650)]
    assert path_test(st, [(0, 680), (1920, 680)], (960, 900))[1] == "stalled"              # the Jetson's flicker "throw"
    up = [(f, 600 + 15 * f, 420 + 30 * f - 2.5 * f * f) for f in range(12)]                      # curving UP: no gravity
    assert not path_test(up, line, out)[0], path_test(up, line, out)
    random.seed(3)
    noisy = [(f, 600 + 18 * f + random.uniform(-1, 1), 420 - 20 * f + 2 * f * f + random.uniform(-1, 1)) for f in range(18)]
    assert path_test(noisy, line, out)[0], path_test(noisy, line, out)                          # real jitter: still a throw
    assert path_test([(0, 900, 400), (1, 910, 520)], line, out)[1] == "too_short"
    # the detector on pictures: a still band with noise, a 7 px dark object thrown across → one event; noise alone → none
    import numpy as np
    import cv2
    zone = {"line": [[0, 0.5], [1, 0.5]], "outside": [0.5, 0.1],
            "regions": [{"name": "Band 1", "kind": "band", "points": [[0, 0.3], [1, 0.3], [1, 0.7], [0, 0.7]]}]}
    rng = np.random.default_rng(1)
    for case, dirs in (("throw", None), ("throw_out", None), ("out_ignored", ["in"]), ("noise", None), ("flash", None)):
        det = ThrowDetector(zone, {"warmup": 20, **({"dirs": dirs} if dirs else {})}, camera="test")
        x0, y0, x1, y1 = det.box
        base = rng.integers(90, 130, (y1 - y0, x1 - x0)).astype(np.uint8)
        evs, obj = [], {}
        for f in range(80):
            img = cv2.add(base, rng.integers(0, 4, base.shape, dtype=np.uint8))
            col = None
            if case == "throw" and 40 <= f < 59:                          # rises to y≈370, falls over the line (540)
                k = f - 40
                x, y = 500 + 22 * k, 420 + (-20 * k + 2.0 * k * k)
                cv2.circle(img, (int(x - x0), int(y - y0)), 4, 20, -1)
                col = cv2.cvtColor(img, cv2.COLOR_GRAY2BGRA)               # the colour copy (RGBA as the pipeline's):
                cv2.circle(col, (int(x - x0), int(y - y0)), 4, (255, 0, 0, 255), -1)   # the object is red (RGBA order)
                obj[f] = (int(x), int(y))
            if case in ("throw_out", "out_ignored") and 40 <= f < 59:     # from the inside (below) up over the line
                k = f - 40
                x, y = 500 + 22 * k, 660 - 30 * k + 0.8 * k * k
                cv2.circle(img, (int(x - x0), int(y - y0)), 4, 20, -1)
            if case == "flash" and f == 50:
                img = cv2.add(img, 120)                                    # headlights: the whole band at once
            new = det.feed(f, f / 30, img, [], col)
            if new and case == "throw":                                   # the picture is made at once (as the pipeline)
                full = np.full((1080, 1920, 3), (60, 120, 40), np.uint8)   # (a green scene, taken after the throw)
                ai = det.alert_image(new[0], full, "Thrown IN 12:00:00")
                small = det.alert_image(new[0], cv2.resize(full, (960, 540)))   # another frame size: drawn to scale
            evs += new
        if case == "throw":
            assert len(evs) == 1 and evs[0]["curve"] == "parabola" and evs[0]["dir"] == "in", (evs, det.summary())
            rv = det.review_image(evs[0])
            assert rv.shape[1] == 6 * det.c["crop_px"], rv.shape
            # the alert picture: the whole colour frame, the object (red) in the air inside a yellow ring, the path drawn
            fc, cx, cy = det._crossing_point(evs[0])
            assert fc in obj and abs(obj[fc][0] - cx) <= 2 and abs(obj[fc][1] - cy) <= 2, (fc, cx, cy, obj.get(fc))
            assert ai.shape == (1080, 1920, 3) and (full == (60, 120, 40)).all(), ai.shape    # the frame itself untouched
            assert tuple(ai[int(cy), int(cx)]) == (0, 0, 255), ai[int(cy), int(cx)]           # the object, red, not drawn over
            ring = [ai[int(cy), int(cx) + d] for d in range(16, 64)]
            assert any(abs(int(p[0])) < 40 and p[1] > 200 and p[2] > 200 for p in ring), "no yellow ring"
            p0 = evs[0]["track"][0]
            assert tuple(ai[int(p0[2]), int(p0[1])]) == (0, 255, 255), ai[int(p0[2]), int(p0[1])]   # a dot of the path
            assert (ai[600:1000, 1500:1900] == (60, 120, 40)).all()                      # far from the path + line: the scene as it was
            assert small.shape == (540, 960, 3) and tuple(small[int(cy / 2), int(cx / 2)]) == (0, 0, 255), small[int(cy / 2), int(cx / 2)]
            assert all(fr != fc for fr, _g, _c in det.recent)               # (it has left the 16 kept frames by now)
            bare = det.alert_image(evs[0], full)                            # the ring + path on the frame alone
            assert tuple(bare[int(cy), int(cx)]) == (60, 120, 40) and tuple(bare[int(p0[2]), int(p0[1])]) == (0, 255, 255)
        elif case == "throw_out":
            assert len(evs) == 1 and evs[0]["dir"] == "out", (evs, det.summary())
            assert det.review_image(evs[0]).shape[1] == 6 * det.c["crop_px"]
        elif case == "out_ignored":                                         # the same throw, the camera watches "in" only
            assert not evs and det.stats["wrong_direction"] >= 1, (evs, det.summary())
        else:
            assert not evs, (case, evs)
        if case == "flash":
            assert det.stats["scene_change_frames"] >= 1, det.summary()
    # a no-detection region over the throw's path: nothing reported
    zi = {**zone, "regions": zone["regions"] + [{"name": "Neighbour", "kind": "ignore", "points": [[0.2, 0], [0.9, 0], [0.9, 1], [0.2, 1]]}]}
    det = ThrowDetector(zi, {"warmup": 20}, camera="test")
    x0, y0, x1, y1 = det.box
    evs = []
    for f in range(80):
        img = cv2.add(base, rng.integers(0, 4, base.shape, dtype=np.uint8))
        if 40 <= f < 59:
            k = f - 40
            cv2.circle(img, (int(500 + 22 * k - x0), int(420 - 20 * k + 2.0 * k * k - y0)), 4, 20, -1)
        evs += det.feed(f, f / 30, img, [])
    assert not evs, evs
    # a camera reconnect in the middle of a throw: rewarm() drops the half track and learns the background again
    det = ThrowDetector(zone, {"warmup": 20}, camera="test")
    x0, y0, x1, y1 = det.box
    evs = []
    for f in range(80):
        img = cv2.add(base, rng.integers(0, 4, base.shape, dtype=np.uint8))
        if f == 49:
            det.rewarm()
        if 40 <= f < 59:
            k = f - 40
            cv2.circle(img, (int(500 + 22 * k - x0), int(420 - 20 * k + 2.0 * k * k - y0)), 4, 20, -1)
        evs += det.feed(f, f / 30, img, [])
    assert not evs and det.stats["rewarms"] == 1, (evs, det.summary())
    # a person walking through the band: its motion is ignored (spots on a person box)
    det = ThrowDetector(zone, {"warmup": 20}, camera="test")
    x0, y0, x1, y1 = det.box
    evs = []
    for f in range(80):
        img = base.copy()
        px = 300 + 12 * f
        box = (px, 420, 40, 120)
        if f > 30:
            cv2.rectangle(img, (px - x0 + 15, 420 - y0), (px - x0 + 22, 420 - y0 + 7), 10, -1)   # a hand-sized spot on him
        evs += det.feed(f, f / 30, img, [box] if f > 30 else [])
    assert not evs and det.stats["spots_on_person"] > 0, det.summary()
    # two walls in one picture (4 Dec 2026): the throw over the horizontal wall is judged against it, whichever is first
    far = {"points": [[0.97, 0.0], [0.97, 1.0]], "outside": [0.99, 0.5]}
    wall = {"points": zone["line"], "outside": zone["outside"]}
    for perims in ([far, wall], [wall, far]):
        det = ThrowDetector({**zone, "perimeters": perims}, {"warmup": 20}, camera="test")
        x0, y0, x1, y1 = det.box
        base = rng.integers(90, 130, (y1 - y0, x1 - x0)).astype(np.uint8)
        evs = []
        for f in range(80):
            img = cv2.add(base, rng.integers(0, 4, base.shape, dtype=np.uint8))
            if 40 <= f < 59:
                k = f - 40
                cv2.circle(img, (int(500 + 22 * k - x0), int(420 + (-20 * k + 2.0 * k * k) - y0)), 4, 20, -1)
            evs += det.feed(f, f / 30, img, [])
        assert len(evs) == 1 and evs[0]["dir"] == "in", (perims[0], evs, det.summary())
        assert det.review_image(evs[0]).shape[1] == 6 * det.c["crop_px"]
    # over the line, not along it (5 Dec 2026): the sliding gate / a vehicle's edge — a fast streak along the line top
    slide = [(f, 600 + 25 * f, 497 + (4 if f >= 5 else 0)) for f in range(12)]     # wobbles 4 px over the line
    assert path_test(slide, line, out, {"min_across_px": 0, "min_cross_deg": 0})[0]  # (passed before: a "throw")
    assert path_test(slide, line, out)[1] == "shallow", path_test(slide, line, out)
    skim = [(f, 600 + 30 * f, 470 + 5 * f) for f in range(12)]                         # slanting along it: 9°
    assert path_test(skim, line, out, {"min_across_px": 0, "min_cross_deg": 0})[0]
    ok, reason, m = path_test(skim, line, out)
    assert reason == "parallel" and m["cross_deg"] < 10, (reason, m)
    for p in (arc(), [(f, 300 + 25 * f, 420 + 12 * f) for f in range(10)], out_throw, noisy):   # real arcs: still throws
        ok, reason, m = path_test(p, line, out)
        assert ok and m["cross_deg"] >= 25 and m["across_px"] >= 100, (reason, m)
    vline, vout = [(960, 0), (960, 1080)], (1500, 540)                                  # a wall seen end-on (clip 1)
    side = [(f, 1150 - 30 * f, 400 - 6 * f + 0.6 * f * f) for f in range(12)]          # thrown in, mostly sideways
    ok, reason, m = path_test(side, vline, vout)
    assert ok and m["dir"] == "in" and m["cross_deg"] > 80, (reason, m)
    assert path_test([(f, 958 + (4 if f >= 5 else 0), 300 + 30 * f) for f in range(12)], vline, vout)[1] == "shallow"   # down the pillar edge
    # a vehicle driving through the band: its motion is ignored (spots on a vehicle box) — the same as a person's
    det = ThrowDetector(zone, {"warmup": 20}, camera="test")
    x0, y0, x1, y1 = det.box
    base = rng.integers(90, 130, (y1 - y0, x1 - x0)).astype(np.uint8)
    evs = []
    for f in range(80):
        img = base.copy()
        vx = 200 + 30 * f
        if f > 30:
            k = f - 31                                                    # a dark spot on the car, rising + falling
            cv2.circle(img, (int(vx + 60 - x0), int(420 + (-20 * k + 2.0 * k * k) - y0)), 4, 20, -1)
        evs += det.feed(f, f / 30, img, [], None, vehicles=[(vx, 300, 160, 400)] if f > 30 else [])
    assert not evs and det.stats["spots_on_vehicle"] > 0, det.summary()
    # (5 Dec 2026) motion just OUTSIDE a passing vehicle's box (a motorbike's front wheel, a trolley load): ignored too
    for margin, want in ((0.0, 1), (0.25, 0)):
        det = ThrowDetector(zone, {"warmup": 20, "vehicle_margin": margin}, camera="test")
        evs = []
        for f in range(80):
            img = cv2.add(base, rng.integers(0, 4, base.shape, dtype=np.uint8))
            if 40 <= f < 59:
                k = f - 40
                cv2.circle(img, (int(500 + 22 * k - x0), int(420 + (-20 * k + 2.0 * k * k) - y0)), 4, 20, -1)
            # the spot moves WITH a vehicle, 30 px ahead of its box's front edge (a motorbike's front wheel): the box
            # widened by vehicle_margin (0.25 x 200 px = 50 px) covers it, the plain box does not
            sx = 500 + 22 * max(0, f - 40)
            evs += det.feed(f, f / 30, img, [(1500, 300, 40, 120)], vehicles=[(sx - 30 - 200, 250, 200, 500)] if 38 <= f < 61 else [])
        assert len(evs) == want, (margin, evs, det.summary())
    det = ThrowDetector(zone, {"warmup": 20}, camera="test")                # a parked car elsewhere: the throw is found
    evs = []
    for f in range(80):
        img = cv2.add(base, rng.integers(0, 4, base.shape, dtype=np.uint8))
        if 40 <= f < 59:
            k = f - 40
            cv2.circle(img, (int(500 + 22 * k - x0), int(420 + (-20 * k + 2.0 * k * k) - y0)), 4, 20, -1)
        evs += det.feed(f, f / 30, img, [(1500, 300, 40, 120)], vehicles=[(1600, 350, 250, 300)])
    assert len(evs) == 1 and evs[0]["dir"] == "in" and not det.stats["spots_on_vehicle"], (evs, det.summary())
    # the sliding gate on pictures: a dark bar gliding along the line top, its edge wobbling over the line → no throw
    for before in (True, False):                                              # (before 5 Dec 2026: a "throw")
        det = ThrowDetector(zone, {"warmup": 20, **({"min_cross_deg": 0, "min_across_px": 0} if before else {})}, camera="test")
        evs = []
        for f in range(80):
            img = cv2.add(base, rng.integers(0, 4, base.shape, dtype=np.uint8))
            if 30 <= f < 60:
                gx, gy = 300 + 28 * (f - 30), 536 + (8 if (f // 3) % 2 else 0)
                cv2.rectangle(img, (gx - x0, gy - y0 - 3), (gx - x0 + 12, gy - y0 + 3), 15, -1)
            evs += det.feed(f, f / 30, img, [])
        assert len(evs) == (1 if before else 0), (before, evs, det.summary())
    assert det.stats["shallow"] + det.stats["parallel"] >= 1, det.summary()
    print("throw self-test ok", det.summary())
