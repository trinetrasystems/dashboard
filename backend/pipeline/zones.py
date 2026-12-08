"""Perimeter zones of one camera, drawn on the DeepStream page (Perimeter zones) or the Alerts page (Regions), and what a
detection means there.

All points are fractions of the frame (0..1, x right, y down), so they hold for any stream resolution.

    {"line": [[x, y], ...],           # the perimeter line (wall / fence top), a polyline of 2+ points
     "outside": [x, y],               # a point on the OUTSIDE of the line (the inside is the other side)
     "perimeters": [{"points": [[x, y], ...], "outside": [x, y]}, ...],   # 4 Dec 2026: up to 4 perimeter lines (two
                                      # walls in one picture), each with its own outside side; the first is also kept
                                      # in "line" / "outside" (older readers). A point is judged by its NEAREST line.
     "regions": [{"name": "Gate A",   "kind": "watch",  "points": [...]},           # the team's custom rules decide
                 {"name": "Outside", "kind": "near",   "points": [...]},           # the OUTSIDE region along the wall
                                                                                    # (29 Nov 2026; was "near wall"): loitering,
                                                                                    # unattended objects, the thrower
                 {"name": "Inside",  "kind": "inside", "points": [...]},           # the INSIDE region along the wall: shows
                                                                                    # the inside; only the thrower of a throw
                                                                                    # out is looked for there (no alert of its own)
                 {"name": "Road",     "kind": "ignore", "points": [...]},           # never reported
                 {"name": "Band 1",   "kind": "band",   "points": [...]},           # throw band: the strip along the wall
                                                                                    # top watched for thrown objects (motion,
                                                                                    # every frame); needs the perimeter line
                 {"name": "Landing 1","kind": "landing","points": [...]}],          # landing zone: the ground inside where a
                                                                                    # thrown / left object is looked for
     "counts": [{"name": "Main gate", "points": [[x, y], [x, y]], "in": [x, y]}]}   # vehicle counting lines (4 Dec 2026):
                                                                                    # a vehicle crossing one towards the "in"
                                                                                    # point's side = In, the other way = Out
(PERIMETER_THROW_DETECTION_SPEC: wall_top_line / fence_crossing_line = "line", inside_side_point = the side opposite
"outside", wall_top_band = a band region, near_wall_zone = a near region, landing_zone = a landing region.)
Band and landing regions are drawn by the Trinetra team only (DeepStream page) and are not person / object regions:
describe() does not look at them.

(Zones saved before 25 Nov 2026 had "alert": [...] and "ignore": [...] lists: read as regions "Alert 1", "Ignore 1", …)
No-go areas ("alert" regions) are gone since 29 Nov 2026 (the user): an old one is read but means nothing, and the next
save drops it. A PERSON ON THE PERIMETER LINE (the line runs through the person's box) is the breach instead —
"Person climbing over the wall". Since 5 Dec 2026 (the user: false alarms on the gate camera — people walking through the
open gate, the gate-top line across their head / chest, or close past the pillar): the line must run through the LOWER
part of the box (legs / hips, not head / chest; on a near-vertical piece of line through the middle of the box too) —
climb_on_line / climb_pose — and in the live pipeline the same tracked person must stay so for CLIMB_HOLD_S (2 s;
ClimbHold): walking past takes under a second, climbing several.

describe(): the foot point of a box (bottom centre — where the object stands) decides:
    in an ignore region                → None (not reported)
    otherwise                          → {"kind": person|object, "regions": [names of the watch / near regions it is in],
                                          "alert": a person on the perimeter line the climber's way (climb_pose;
                                          the pipeline passes ClimbHold's verdict as climbing=), "outside": outside the line}
    nothing of the above (inside, no region)  → None
cls(): the class written into the image file name (what the Logs / Visits pages show):
    Boundry-object (a person on the perimeter line) > outside-person / outside-object > zone-person / zone-object (a watch region)
Vehicles (4 Dec 2026, the Vehicles tab): a vehicle label (VEHICLE_LABELS — the COCO ones or a site model's "vehicle") is
never a perimeter object: no outside / near / breach meaning (a parked car outside the wall is not an unattended object);
only a watch region (custom rules) reports it. Vehicles are counted on the counting lines (VehicleCounter).
A model trained on the perimeter classes themselves (label Boundry-object / outside-person / outside-object) keeps its
meaning (alert / outside), and the drawn regions are still added.
"""
import math
import re

BREACH = "Boundry-object"
OUTSIDE_PERSON = "outside-person"
OUTSIDE_OBJECT = "outside-object"
ZONE_PERSON = "zone-person"
ZONE_OBJECT = "zone-object"
PERIMETER_CLASSES = {BREACH.lower(), OUTSIDE_PERSON, OUTSIDE_OBJECT}
PERSON_LABELS = {"person", "people", "pedestrian", "human", "outside-person"}
VEHICLE_LABELS = {"vehicle", "car", "motorcycle", "motorbike", "bicycle", "bus", "truck", "van", "auto", "scooter"}
MAX_COUNTS = 4                                        # counting lines per camera
KINDS = ("alert", "watch", "near", "inside", "ignore", "band", "landing", "gate")
DETECTION_KINDS = ("band", "landing", "gate")                 # for the throw / landing detection, not for person / object rules
TEAM_KINDS = ("near", "inside", "band", "landing", "gate")              # drawn on the DeepStream page only (the client's editor keeps them)
MAX_PER_KIND = {"band": 4, "landing": 4}
GROUND_KINDS = ("near", "inside")                     # an outside / inside area can also be a landing-memory area
MAX_GROUND = 6
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$")


def _pt(p):
    return float(p[0]), float(p[1])


def in_polygon(p, poly) -> bool:
    """ray casting; poly = [[x, y], ...] (3+ points)"""
    if len(poly) < 3:
        return False
    x, y = p
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = _pt(poly[i])
        xj, yj = _pt(poly[j])
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _side_of_segment(p, a, b) -> float:
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def _closest_segment(p, line):
    best, seg = None, None
    for i in range(len(line) - 1):
        a, b = _pt(line[i]), _pt(line[i + 1])
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = dx * dx + dy * dy
        t = 0.0 if L == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L))
        q = (a[0] + t * dx, a[1] + t * dy)
        d = (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2
        if best is None or d < best:
            best, seg = d, (a, b)
    return seg


def _extended_side(p, line) -> float:
    """side of p relative to the polyline, the end segments extended beyond the drawn ends (a wall continues)"""
    a, b = _closest_segment(p, line)
    return _side_of_segment(p, a, b)


MAX_PERIMETERS = 4                                    # perimeter lines per camera (4 Dec 2026)


def perimeters(zone) -> list:
    """the camera's perimeter lines [{"points", "outside"}] (4 Dec 2026: several per camera); zones saved before have
    one "line" + "outside" """
    zone = zone or {}
    ps = zone.get("perimeters")
    if isinstance(ps, list) and ps:
        return [{"points": q.get("points") or [], "outside": q.get("outside")} for q in ps
                if isinstance(q, dict) and len(q.get("points") or []) >= 2]
    line = zone.get("line") or []
    return [{"points": line, "outside": zone.get("outside")}] if len(line) >= 2 else []


def nearest_perimeter(p, zone):
    """the perimeter line (with an outside side) nearest to p, or None: with two walls in one picture the nearest wall
    decides inside / outside (one line: that line, as before)"""
    ps = [q for q in perimeters(zone) if q["outside"]]
    if len(ps) <= 1:
        return ps[0] if ps else None
    return min(ps, key=lambda q: _dist_to_line(p, q["points"]))


def is_outside(p, zone) -> bool:
    q = nearest_perimeter(p, zone or {})
    if not q:
        return False
    line, out = q["points"], q["outside"]
    s_out = _extended_side(_pt(out), line)
    s_p = _extended_side(p, line)
    return s_out != 0 and s_p * s_out > 0


CROSSED_REGION = "Perimeter line"       # the region name a person on / crossing the line is reported in
NEAR_LINE = 0.15                        # no near-wall region drawn: "near the wall" = this close to the perimeter line
ASPECT = 16 / 9                         # (in frame heights; x is scaled so a distance is the same in every direction)


def near_wall(p, zone) -> bool:
    """a person standing at p (foot point, fractions of the frame) is near the wall — a possible thrower: in the outside
    region ("near") or the inside region when any is drawn (a throw in is thrown from outside, a throw out from inside),
    else within NEAR_LINE frame heights of a perimeter line"""
    nears = regions(zone or {}, "near") + regions(zone or {}, "inside")
    if nears:
        return any(in_polygon(p, r["points"]) for r in nears)
    return any(_dist_to_line(p, q["points"]) <= NEAR_LINE for q in perimeters(zone))


def regions(zone, kind=None) -> list:
    """the zone's regions (old zones: their alert / ignore lists named Alert 1, Ignore 1, …)"""
    rs = list(zone.get("regions") or [])
    for k in ("alert", "ignore"):
        for i, pts in enumerate(zone.get(k) or [], 1):
            rs.append({"name": f"{k.title()} {i}", "kind": k, "points": pts})
    return [r for r in rs if kind is None or r.get("kind") == kind]


def ground_regions(zone) -> list:
    """the areas the landing memory (PatchCore) watches (29 Nov 2026): the landing zones, and the outside / inside
    regions drawn with "Also watch the ground for objects" ("ground": true)"""
    return [r for r in regions(zone or {}) if r["kind"] == "landing" or (r["kind"] in GROUND_KINDS and r.get("ground"))]


def ground_side(region, zone):
    """the side of a landing-memory area: an outside region is outside, an inside region inside (by what was drawn);
    a landing zone by where most of its area lies (region_side)"""
    return {"near": "outside", "inside": "inside"}.get(region.get("kind")) or region_side(region, zone)


def ignored(p, zone) -> bool:
    """p (fractions) in a no-detection (ignore) region: nothing there is reported — no person / object, no line
    crossing, no throw, no landing (28 Nov 2026: the user's "no detection" area)"""
    return any(in_polygon(p, r["points"]) for r in regions(zone or {}, "ignore"))


def region_side(region, zone):
    """which side of the perimeter line a region lies on: "inside" / "outside" (most of its area), None without a line.
    A landing zone's side decides which throws it confirms: "in" lands inside, "out" lands outside (28 Nov 2026)."""
    pts = region.get("points") or []
    if not any(q["outside"] for q in perimeters(zone)) or len(pts) < 3:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    n_out = n_in = 0
    for i in range(12):                                   # a 12 x 12 grid over the region's box: its area, not its corners
        for j in range(12):
            q = (min(xs) + (max(xs) - min(xs)) * (i + 0.5) / 12, min(ys) + (max(ys) - min(ys)) * (j + 0.5) / 12)
            if in_polygon(q, pts):
                if is_outside(q, zone):
                    n_out += 1
                else:
                    n_in += 1
    if not n_out + n_in:
        return None
    return "outside" if n_out > n_in else "inside"


def target_of(label: str) -> str:
    return "person" if (label or "").strip().lower() in PERSON_LABELS else "object"


def is_vehicle(label: str) -> bool:
    return (label or "").strip().lower() in VEHICLE_LABELS


def box_on_line(box, line) -> bool:
    """box = (left, top, width, height) as fractions of the frame: the perimeter line runs through it (a point of the
    line inside the box, or a line segment crossing one of its sides)"""
    if len(line or []) < 2:
        return False
    l, t, r, b = box[0], box[1], box[0] + box[2], box[1] + box[3]
    pts = [_pt(p) for p in line]
    if any(l <= x <= r and t <= y <= b for x, y in pts):
        return True
    sides = [((l, t), (r, t)), ((r, t), (r, b)), ((r, b), (l, b)), ((l, b), (l, t))]
    return any(_segments_cross(pts[i], pts[i + 1], a, c) for i in range(len(pts) - 1) for a, c in sides)


CLIMB_LOW_FRAC = 0.4       # Fix A: the line must run through the LOWEST 40 % of the person box (legs / hips at the wall top)
CLIMB_STEEP_DEG = 60.0     # a perimeter segment steeper than this (degrees from the horizontal, x scaled by ASPECT) is
                           # "near-vertical" (a pillar edge, a wall seen end-on) …
CLIMB_STEEP_MID = 0.5      # … there the line must run through the MIDDLE 50 % of the box's width as well (inside that
                           # lowest part): the body straddles the line, not just one edge of the box brushing past it
CLIMB_BELOW_FRAC = 0.2     # Fix C (5 Dec 2026): at least this much of the box must hang BELOW the wall / gate top (legs on the
                           # camera's side) — a person behind the gate / wall shows only the upper body, the box ending AT the top
CLIMB_HOLD_S = 2.0         # Fix B: on the line (Fix A) for this long, the same tracked person → the climbing breach
CLIMB_GAP_S = 0.6          # a gap this short in the run (a frame or two missed, the box jittering off the line) is no break
CLIMB_ANON_R = 0.05        # a person without a track id: the same person = within this many frame heights of the last box


def _clip(a, b, rect):
    """the part of the segment a → b inside rect (x0, y0, x1, y1), or None (Liang–Barsky)"""
    x0, y0, x1, y1 = rect
    dx, dy = b[0] - a[0], b[1] - a[1]
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, a[0] - x0), (dx, x1 - a[0]), (-dy, a[1] - y0), (dy, y1 - a[1])):
        if p == 0:
            if q < 0:
                return None
            continue
        r = q / p
        if p < 0:
            t0 = max(t0, r)
        else:
            t1 = min(t1, r)
        if t0 > t1:
            return None
    return (a[0] + t0 * dx, a[1] + t0 * dy), (a[0] + t1 * dx, a[1] + t1 * dy)


def climb_on_line(box, line, low_frac: float = CLIMB_LOW_FRAC, steep_deg: float = CLIMB_STEEP_DEG,
                  steep_mid: float = CLIMB_STEEP_MID, below_frac: float = CLIMB_BELOW_FRAC, skip=()) -> bool:
    """box = (left, top, width, height) as fractions of the frame: a person box the perimeter line runs through the way a
    CLIMBER's does (5 Dec 2026, the user: the gate camera's false "climbing" alerts). Before, any box the line touched
    was a climber (box_on_line): a person walking through the open gate (the gate-top line across the head / chest) or
    close past the pillar was a Critical alert. A climber has the wall top at the legs / hips, so:
      · the line must run through the LOWEST low_frac of the box (its full width, that strip's height), and
      · on a near-vertical segment (steeper than steep_deg: the gate pillar's edge, a wall seen end-on) that is not
        enough — a walker right beside such a line has it through the lower box too (it runs top to bottom through the
        box's side). There the line must also pass through the MIDDLE steep_mid of the box's width inside that strip:
        the body straddles the line. A box only brushed by its edge is no climber.
    Why 60° and not 45°: the road-side camera's wall top is drawn at 40–55° (a wall running away from the camera) — a
    real climber there must still count as "on the line" with the plain lower-part test. The gate camera's pillar edge
    is 80° (the short corner piece at its top 56°, flat enough to count as the gate top).
    One frame is never enough on its own in the live pipeline: ClimbHold (Fix B) wants this for CLIMB_HOLD_S.
    Known limits (measured on 345 eye-labelled gate-camera frames, 5 Dec 2026): a person standing / walking BEHIND the
    closed gate or the low wall shows only the upper body, the box ending at the gate top — in one picture exactly a
    person standing on it, so still counted; and one sitting astride the wall top has the line at about 55 % of the box
    height, above the lowest 40 % — not counted (low_frac 0.5 would count it)."""
    if len(line or []) < 2:
        return False
    l, t, w, h = box[0], box[1], box[2], box[3]
    r, b = l + w, t + h
    low = (l, b - low_frac * h, r, b)
    m = (1 - steep_mid) / 2 * w
    mid = (l + m, b - low_frac * h, r - m, b)
    pts = [_pt(p) for p in line]
    for i, (a, c) in enumerate(zip(pts, pts[1:])):
        if i in skip or not _clip(a, c, low):         # skip: segments of an OPEN gate (gates.py) — no climbing there
            continue
        ang = math.degrees(math.atan2(abs(c[1] - a[1]), abs(c[0] - a[0]) * ASPECT))
        if ang > steep_deg:
            if _clip(a, c, mid):
                return True
            continue
        # Fix C (5 Dec 2026, the user: 17 of 55 alerts were people walking BEHIND the gate / the road-side wall, legs hidden):
        # the wall top must cross the box at least below_frac of its height ABOVE the box's bottom — the climber's legs
        # hang on the camera's side of the wall. The line's height is taken where it runs across the box (middle of the
        # overlap). Steep segments (a pillar edge seen end-on) keep the straddle test above.
        if _below_share((l, t, r, b), a, c) >= below_frac:
            return True
    return False


def _below_share(rect, a, c, n: int = 11) -> float:
    """the share of the box (left, top, right, bottom) lying BELOW the segment a–c (the camera's side of a wall top),
    over the part of the box's width the segment spans — sampled at n columns (works for flat and diagonal walls)"""
    l, t, r, b = rect
    h = max(1e-9, b - t)
    x0, x1 = max(l, min(a[0], c[0])), min(r, max(a[0], c[0]))
    if x1 < x0 or c[0] == a[0]:
        return 0.0
    tot = 0.0
    for k in range(n):
        x = x0 + (x1 - x0) * k / (n - 1)
        yl = a[1] + (c[1] - a[1]) * (x - a[0]) / (c[0] - a[0])
        tot += min(h, max(0.0, b - max(yl, t)))
    return tot / n / h


RIDER_IOA = 0.3                                       # (5 Dec 2026) this much of a person box on a vehicle box = a rider


def on_vehicle(box, vehicles, ioa: float = RIDER_IOA, margin: float = 0.15) -> bool:
    """a person box mostly on a (slightly widened) vehicle box: a rider on a motorbike / scooter / tractor or a person in
    a vehicle — never a climber (5 Dec 2026, the user: a rider stopping at the gate opening on the perimeter line was
    'Person climbing over the wall'). Boxes (left, top, width, height) in the same units."""
    area = max(1e-9, box[2] * box[3])
    for v in vehicles or ():
        vx, vy, vw, vh = v[0] - margin * v[2], v[1] - margin * v[3], v[2] * (1 + 2 * margin), v[3] * (1 + 2 * margin)
        ix = max(0.0, min(box[0] + box[2], vx + vw) - max(box[0], vx))
        iy = max(0.0, min(box[1] + box[3], vy + vh) - max(box[1], vy))
        if ix * iy / area > ioa:
            return True
    return False


def climb_pose(label: str, box, zone, frame_w: float, frame_h: float, off=()) -> bool:
    """Fix A for one detection (box in pixels): a person (not a model's outside-person) whose box a perimeter line runs
    through the way a climber's does (climb_on_line), not in a no-detection region. Geometry of one frame only."""
    lab = (label or "").strip().lower()
    if target_of(lab) != "person" or lab == OUTSIDE_PERSON:
        return False
    zone = zone or {}
    if ignored(((box[0] + box[2] / 2) / frame_w, (box[1] + box[3]) / frame_h), zone):
        return False
    fb = (box[0] / frame_w, box[1] / frame_h, box[2] / frame_w, box[3] / frame_h)
    return any(climb_on_line(fb, q["points"], skip={si for pi, si in off if pi == k}) for k, q in enumerate(perimeters(zone)))


class ClimbHold:
    """Fix B (5 Dec 2026, the user): walking past the perimeter line takes under a second, climbing over the wall takes
    several. The climbing breach ("Person climbing over the wall", Critical) is raised only when the SAME tracked person
    has been on the line the climber's way (climb_pose, Fix A) for hold_s seconds; from then on every frame it stays so
    is the breach (as before: the alert rule's own repeat / cooldown decides the messages). A gap of up to gap_s
    between two such frames (a frame the detector missed, the box jittering off the line for a moment, the frame skip)
    does not break the run; a longer one starts it again. Frames before hold_s are simply not breaches — the person is
    still an outside / near / watch-region detection as usual.
    A person WITHOUT a track id (the tracker has not taken the box on yet, or lost it): not dropped — a climber must not
    escape the alert because the tracker missed him — but followed by place: the nearest such box of the same camera
    within anon_r frame heights of the last one (and seen within gap_s) is the same person; the same hold_s applies.
    At most max_anon such places per camera (the oldest goes). Entries not seen for forget_s are dropped (prune):
    the memory stays bounded."""

    def __init__(self, hold_s: float = CLIMB_HOLD_S, gap_s: float = CLIMB_GAP_S, forget_s: float = 10.0,
                 anon_r: float = CLIMB_ANON_R, max_anon: int = 32):
        self.hold_s, self.gap_s, self.forget_s = float(hold_s), float(gap_s), float(forget_s)
        self.anon_r, self.max_anon = float(anon_r), int(max_anon)
        self.t = {}                                   # (camera, track | ("anon", n)) → [run start, last on, last seen, foot]
        self.n_anon = 0

    def _anon_key(self, cam, foot, now):
        best, key = None, None
        for k, st in self.t.items():
            if k[0] != cam or not isinstance(k[1], tuple) or now - st[1] > self.gap_s:
                continue
            d = (((st[3][0] - foot[0]) * ASPECT) ** 2 + (st[3][1] - foot[1]) ** 2) ** 0.5
            if d <= self.anon_r and (best is None or d < best):
                best, key = d, k
        if key is None:
            mine = sorted((k for k in self.t if k[0] == cam and isinstance(k[1], tuple)), key=lambda k: self.t[k][2])
            for k in mine[:max(0, len(mine) - self.max_anon + 1)]:
                del self.t[k]
            self.n_anon += 1
            key = (cam, ("anon", self.n_anon))
        return key

    def update(self, cam: str, track, on: bool, foot, now: float) -> bool:
        """on = climb_pose() of this frame's box; foot = (x, y) fractions → True while it is the climbing breach"""
        if track is None:
            if not on:
                return False                          # (an untracked box off the line: nothing to remember)
            k = self._anon_key(cam, foot, now)
        else:
            k = (cam, track)
        st = self.t.get(k)
        if not on:
            if st is not None:
                st[2], st[3] = now, foot
            return False
        if st is None or st[0] is None or now - st[1] > self.gap_s:
            st = [now, now, now, foot]                # a new run starts on this frame
        st[1], st[2], st[3] = now, now, foot
        self.t[k] = st
        return now - st[0] >= self.hold_s

    def prune(self, now: float):
        for k in [k for k, v in self.t.items() if now - v[2] > self.forget_s]:
            del self.t[k]


def describe(label: str, box, zone, frame_w: float, frame_h: float, climbing=None):
    """box = (left, top, width, height) in pixels of a frame_w x frame_h frame → what the object means here, or None.
    climbing: the live pipeline's verdict for this person (ClimbHold: on the line the climber's way for CLIMB_HOLD_S);
    None (tools, tests, anything without tracks) = this frame's geometry alone decides (climb_pose)."""
    zone = zone or {}
    foot = ((box[0] + box[2] / 2) / frame_w, (box[1] + box[3]) / frame_h)
    if any(in_polygon(foot, r["points"]) for r in regions(zone, "ignore")):
        return None
    lab = (label or "").strip().lower()
    if lab in VEHICLE_LABELS:                         # a vehicle: only a watch region (custom rules) reports it
        names = [r["name"] for r in regions(zone, "watch") if in_polygon(foot, r["points"])]
        return {"kind": "object", "regions": names, "alert": False, "outside": False, "near": False} if names else None
    names, alert, near = [], lab == BREACH.lower(), False
    for r in regions(zone):
        if r["kind"] in ("ignore", "alert", "inside") or r["kind"] in DETECTION_KINDS:
            continue                                  # (old no-go areas: nothing since 29 Nov 2026; inside: thrower only)
        if in_polygon(foot, r["points"]):
            names.append(r["name"])
            near = near or r["kind"] == "near"
    if target_of(lab) == "person" and lab != OUTSIDE_PERSON and \
            (climb_pose(lab, box, zone, frame_w, frame_h) if climbing is None else climbing):
        alert = True                                  # a person ON the perimeter line (legs / hips): climbing over the wall
        names.append(CROSSED_REGION)
    outside = lab in (OUTSIDE_PERSON, OUTSIDE_OBJECT) or is_outside(foot, zone)
    if not (names or alert or outside):
        return None
    kind = "person" if lab == OUTSIDE_PERSON else ("object" if lab in (OUTSIDE_OBJECT, BREACH.lower()) else target_of(lab))
    return {"kind": kind, "regions": names, "alert": alert, "outside": outside, "near": near}




CROSS_MARGIN = 0.03                     # a crossing's foot point must be this far (frame heights) from the line on each side


def cross_side(foot, zone):
    """where a foot point counts for a crossing: "out" / "in" / None (neither). 5 Dec 2026 (the user): within CROSS_MARGIN
    of the line is neither (a box wobbling on the line), and when the camera has inside regions ("Inside" ground, drawn on
    the DeepStream page) only a foot point IN one of them is "in" — a person behind a gate or wall whose legs are hidden
    has the box's bottom on the line and never reaches the inside ground, a real climber lands there"""
    q = nearest_perimeter(foot, zone or {})
    if not q or _dist_to_line(foot, q["points"]) < CROSS_MARGIN:
        return None
    if is_outside(foot, zone):
        return "out"
    ins = regions(zone or {}, "inside")
    if ins:
        return "in" if any(in_polygon(foot, r["points"]) for r in ins) else None
    return "in"


class LineCrossing:
    """Person crossed the wall (spec §7.2 crossed_line / §7.6 person_crossed_fence): a tracked person whose foot point
    was OUTSIDE the perimeter line for `need` observations and then INSIDE for `need` observations has crossed — once per
    track. `need` > 1 so a box wobbling on the line (detector jitter) is not a crossing; "outside" / "inside" as
    cross_side (clear of the line; with inside regions drawn, inside = in one of them; in between changes nothing).
    Tracks not seen for `forget_s` are dropped (memory stays bounded)."""

    def __init__(self, need: int = 3, forget_s: float = 10.0):
        self.need, self.forget_s = need, forget_s
        self.t = {}                                   # (camera, track) → [outside_run, inside_run_after, crossed, last]
        self.out_foot = {}                            # (camera, track) → its last foot point outside (which gate it came by)

    def update(self, cam: str, track, foot, zone, now: float) -> bool:
        """foot = (x, y) as fractions of the frame → True exactly once, on the observation that completes a crossing"""
        if track is None or not any(q["outside"] for q in perimeters(zone)):
            return False
        k = (cam, track)
        if ignored(foot, zone):                       # a no-detection region: never a crossing (the track starts again)
            self.t.pop(k, None)
            return False
        st = self.t.get(k) or [0, 0, False, now]
        st[3] = now
        side = cross_side(foot, zone)
        if side is None:                              # on the line / between the line and the inside ground: no change
            self.t[k] = st
            return False
        if side == "out":
            self.out_foot[k] = foot
            if st[1]:                                 # back outside before the crossing completed: start again
                st[0], st[1] = 0, 0
            st[0] += 1
        elif st[0] >= self.need and not st[2]:
            st[1] += 1
            if st[1] >= self.need:
                st[2] = True
                self.t[k] = st
                return True
        else:
            st[0] = 0                                 # inside without a full outside run first: not a crossing
        self.t[k] = st
        return False

    def prune(self, now: float):
        for k in [k for k, v in self.t.items() if now - v[3] > self.forget_s]:
            del self.t[k]
            self.out_foot.pop(k, None)


GATE_PAD = 0.012                        # a gate region "covers" a line segment within this distance (frame heights) …
GATE_SHARE = 0.2                        # … along at least this share of the segment's length
GATE_MIN_LEN = 0.03                     # … or along at least this length (frame heights): a narrow gate area on a long line


def segment_at(p, zone):
    """(perimeter index, segment index) of the perimeter segment nearest to p (fractions of the frame), or None"""
    best, key = None, None
    for k, q in enumerate(perimeters(zone or {})):
        pts = q["points"]
        for i in range(len(pts) - 1):
            d = _dist_to_line(p, [pts[i], pts[i + 1]])
            if best is None or d < best:
                best, key = d, (k, i)
    return key


def gate_segments(zone) -> dict:
    """{gate region name: {(perimeter index, segment index)}}: the perimeter segments each gate region covers (5 Dec 2026,
    the user: an OPEN gate's line raises no climbing / crossing / throw). A segment is the gate's when GATE_SHARE of it
    lies in the gate region or within GATE_PAD of it."""
    out = {}
    for r in regions(zone or {}, "gate"):
        poly = r["points"]
        ring = list(poly) + [poly[0]]
        segs = set()
        for k, q in enumerate(perimeters(zone or {})):
            pts = [_pt(p) for p in q["points"]]
            for i, (a, c) in enumerate(zip(pts, pts[1:])):
                n, hit = 21, 0
                for j in range(n):
                    x = (a[0] + (c[0] - a[0]) * j / (n - 1), a[1] + (c[1] - a[1]) * j / (n - 1))
                    if in_polygon(x, poly) or _dist_to_line(x, ring) <= GATE_PAD:
                        hit += 1
                seg_len = math.hypot((c[0] - a[0]) * ASPECT, c[1] - a[1])
                if hit / n >= GATE_SHARE or hit / n * seg_len >= GATE_MIN_LEN:
                    segs.add((k, i))
        out[r["name"]] = segs
    return out


def count_lines(zone) -> list:
    """the camera's usable counting lines (2+ points and an In side)"""
    return [c for c in ((zone or {}).get("counts") or []) if len(c.get("points") or []) >= 2 and c.get("in")]


def _dist_to_line(p, line) -> float:
    """distance from p to the polyline, in frame heights (x scaled by ASPECT, so it is the same in every direction)"""
    best = None
    for i in range(len(line) - 1):
        a, b = _pt(line[i]), _pt(line[i + 1])
        ax, ay, bx, by, px, py = a[0] * ASPECT, a[1], b[0] * ASPECT, b[1], p[0] * ASPECT, p[1]
        dx, dy = bx - ax, by - ay
        L = dx * dx + dy * dy
        t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
        d = ((px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2) ** 0.5
        best = d if best is None else min(best, d)
    return best if best is not None else 1e9


def _line_length(line) -> float:
    return sum((((_pt(line[i + 1])[0] - _pt(line[i])[0]) * ASPECT) ** 2 + (_pt(line[i + 1])[1] - _pt(line[i])[1]) ** 2) ** 0.5
               for i in range(len(line) - 1))


def _extended(line, margin: float) -> list:
    """the polyline with its two end segments made `margin` (frame heights) longer: a vehicle whose box point passes
    just beside a drawn end still crosses"""
    pts = [list(_pt(p)) for p in line]
    for i, j in ((0, 1), (-1, -2)):
        a, b = pts[i], pts[j]
        dx, dy = (a[0] - b[0]) * ASPECT, a[1] - b[1]
        L = (dx * dx + dy * dy) ** 0.5
        if L > 0:
            pts[i] = [a[0] + dx / L * margin / ASPECT, a[1] + dy / L * margin]
    return pts


def crosses_line(p, q, line, margin: float = 0.0) -> bool:
    """the straight path p → q passes through the (extended) polyline"""
    ext = _extended(line, margin)
    return any(_segments_cross(_pt(p), _pt(q), ext[i], ext[i + 1]) for i in range(len(ext) - 1))


class VehicleCounter:
    """Vehicle counting (4 Dec 2026, the Vehicles tab): a tracked vehicle's box point (bottom centre: where it stands)
    is followed per counting line. A side is CONFIRMED after `need` observations in a row on it, more than `dead` frame
    heights from the line (a box wobbling on the line never counts); the NEW side needs 2 x `dead` (a bumper poking over
the line and backing off is no crossing). When the confirmed side changes, the path from the
    last point on the old side to the first point on the new side must pass THROUGH the drawn line (± `margin` at its
    ends) — a vehicle going around the end of a short line does not count. Towards the line's In side = "in", else
    "out"; each track counts at most once per line and direction (a vehicle wobbling back and forth on the line is one
    vehicle). A track first seen already past the line has no old side: no count. The tracker can give a vehicle a new
    id right at the line: a new track appearing within `relink_r` of a track lost less than `relink_s` ago takes over
    its state. Tracks not seen for `forget_s` are dropped (memory bounded).

    ONE VEHICLE = ONE COUNT (6 Dec 2026, the user: "three counting lines represent the same in and out; road camera and
    gate camera both show two in and two out for the same vehicle"): every counting line of the site is the same
    entrance. A crossing is counted only when it is not the same vehicle as a count already made:
    - the same track (or the track it was relinked from) counted on this camera less than `track_s` ago — another line,
      or the other way back (a big truck cut off at the picture's edge, or two lines a vehicle crosses at once);
    - another track on this camera, the same way, less than `dup_s` ago and within `dup_r` (the tracker split it);
    - a count the same way on ANOTHER camera less than `site_s` ago that no other count was matched to yet (the road
      camera's line and the gate camera's lines are passed seconds apart: 3–8 s on 5–6 Dec). One-to-one, so two
      vehicles in a row still count two. site_s = 0: cameras counted apart.
    - (8 Dec 2026, the user: "fix it") the CONTAINER / TRAILER of a long truck: the detector boxes the cab and the
      container apart, so a container truck counted twice — the cab, then the container 1–9 s later (19 of 678 gate
      counts 6–8 Dec, all eye-checked). A crossing whose box is a truck BODY (reaches the picture's bottom, tall:
      y2 - y1 >= body_h, and wide or high: x2 - x1 >= body_w or y1 <= body_top) less than `trailer_s` after the LAST
      count the same way on this camera, when that count's box was a CAB (narrow and tall at the picture's bottom:
      x2 - x1 <= cab_w, y2 - y1 >= cab_h, y2 >= cab_bottom), is that truck's container: not counted. Replayed on all
      647 gate counts 6–8 Dec with their boxes (21 eye-checked doubles): 19 dropped, no real vehicle dropped; missed:
      a cab 34 s before its container, and one container boxed twice 8 s apart without a cab. body_h keeps a low
      wide car (an SUV 9 s after a white car, 8 Dec 17:24) counted. Without a box (box=None) this check is off.
    The first count wins (its picture is the one written); the others are kept in `skipped` for the log."""

    def __init__(self, need: int = 3, dead: float = 0.012, margin: float = 0.03, forget_s: float = 10.0,
                 relink_s: float = 1.5, relink_r: float = 0.06, track_s: float = 30.0, dup_s: float = 3.0,
                 dup_r: float = 0.10, site_s: float = 15.0, trailer_s: float = 15.0, cab_w: float = 0.40,
                 cab_h: float = 0.35, cab_bottom: float = 0.97, body_bottom: float = 0.95, body_w: float = 0.50,
                 body_top: float = 0.30, body_h: float = 0.55):
        self.need, self.dead, self.margin, self.forget_s = need, dead, margin, forget_s
        self.relink_s, self.relink_r = relink_s, relink_r
        self.track_s, self.dup_s, self.dup_r, self.site_s = track_s, dup_s, dup_r, site_s
        self.trailer_s, self.cab_w, self.cab_h, self.cab_bottom = trailer_s, cab_w, cab_h, cab_bottom
        self.body_bottom, self.body_w, self.body_top, self.body_h = body_bottom, body_w, body_top, body_h
        self.t = {}                     # (camera, line name, track) → state dict
        self.root = {}                  # (camera, track) → the track it was relinked from (first id of the vehicle)
        self.done = []                  # counts made: {cam, track, way, foot, t, matched}
        self.skipped = []               # (camera, line, way, track, why) not counted: the pipeline logs them

    @staticmethod
    def _side(p, line) -> int:
        s = _extended_side(p, line)
        return 1 if s > 0 else (-1 if s < 0 else 0)

    def _relink(self, cam, name, track, foot, now):
        best, key = None, None
        for k, st in self.t.items():
            if k[0] != cam or k[1] != name or k[2] == track or st["last"] is None:
                continue
            if 0.25 <= now - st["t"] <= self.relink_s:
                d = (((st["last"][0] - foot[0]) * ASPECT) ** 2 + (st["last"][1] - foot[1]) ** 2) ** 0.5
                if d <= self.relink_r and (best is None or d < best):
                    best, key = d, k
        if key is None:
            return None
        st = self.t.pop(key)
        st["relinked"] = st.get("relinked", 0) + 1
        self.root[(cam, track)] = self.root.get((cam, key[2]), key[2])
        if len(self.root) > 5000:                     # bounded: the oldest half goes
            for k in list(self.root)[:2500]:
                del self.root[k]
        return st

    def _cab(self, b) -> bool:
        return b is not None and b[3] >= self.cab_bottom and b[3] - b[1] >= self.cab_h and b[2] - b[0] <= self.cab_w

    def _body(self, b) -> bool:
        return b is not None and b[3] >= self.body_bottom and b[3] - b[1] >= self.body_h and \
               (b[2] - b[0] >= self.body_w or b[1] <= self.body_top)

    def _same_vehicle(self, cam, track, way, foot, now, box=None):
        """why this crossing is a vehicle counted already, or None (→ counted, remembered)"""
        keep = max(self.track_s, self.dup_s, self.site_s, self.trailer_s)
        self.done = [d for d in self.done if now - d["t"] <= keep]
        root = self.root.get((cam, track), track)
        for d in self.done:
            if d["cam"] == cam and d["track"] == root and now - d["t"] <= self.track_s:
                return f"same vehicle (track {root}) counted {d['way']} {now - d['t']:.0f} s ago"
        for d in self.done:
            if d["cam"] == cam and d["way"] == way and now - d["t"] <= self.dup_s and \
                    (((d["foot"][0] - foot[0]) * ASPECT) ** 2 + (d["foot"][1] - foot[1]) ** 2) ** 0.5 <= self.dup_r:
                return f"same vehicle as track {d['track']} (same spot, {now - d['t']:.1f} s ago)"
        if self._body(box):                           # a truck body right after a cab: that truck's container
            last = next((d for d in reversed(self.done) if d["cam"] == cam and d["way"] == way), None)
            if last is not None and now - last["t"] <= self.trailer_s and self._cab(last.get("box")):
                return f"container / trailer of the truck counted as track {last['track']} ({now - last['t']:.0f} s ago)"
        if self.site_s > 0:
            for d in self.done:                       # oldest first
                if d["cam"] != cam and d["way"] == way and not d["matched"] and now - d["t"] <= self.site_s:
                    d["matched"] = True
                    return f"same vehicle as {d['cam']} track {d['track']} ({way} {now - d['t']:.0f} s ago)"
        self.done.append({"cam": cam, "track": root, "way": way, "foot": foot, "t": now, "matched": False,
                          "box": tuple(box) if box is not None else None})
        return None

    def update(self, cam: str, track, foot, zone, now: float, box=None) -> list:
        """foot = (x, y) fractions of the frame, box = (x1, y1, x2, y2) fractions or None → [(line name, "in" | "out"),
        …] completed on this observation"""
        lines = count_lines(zone)
        if track is None or not lines:
            return []
        out = []
        ign = ignored(foot, zone)
        for c in lines:
            name, line = c["name"], c["points"]
            k = (cam, name, track)
            st = self.t.get(k)
            if st is None:
                st = self._relink(cam, name, track, foot, now) or \
                    {"side": 0, "cand": 0, "run": 0, "conf_pt": None, "new_pt": None, "done": set(), "last": None}
                self.t[k] = st
            st["t"], st["last"] = now, foot
            if ign:                                   # a no-detection region: nothing counts there (the run starts again)
                st["cand"], st["run"], st["new_pt"] = 0, 0, None
                continue
            if _dist_to_line(foot, line) < self.dead:
                continue                              # on the line: no side
            s = self._side(foot, line)
            if s == 0:
                continue
            if st["side"] == 0:                       # no confirmed side yet: the first `need` in a row confirm it
                st["run"] = st["run"] + 1 if s == st["cand"] else 1
                st["cand"] = s
                if st["run"] >= self.need:
                    st["side"], st["conf_pt"], st["cand"], st["run"] = s, foot, 0, 0
                continue
            if s == st["side"]:                       # still / back on the confirmed side
                st["conf_pt"], st["cand"], st["run"], st["new_pt"] = foot, 0, 0, None
                continue
            if _dist_to_line(foot, line) < 2 * self.dead:
                continue                              # only just past the line: not yet evidence of a crossing
            if s != st["cand"]:
                st["cand"], st["run"], st["new_pt"] = s, 0, foot
            st["run"] += 1
            if st["run"] < self.need:
                continue
            through = crosses_line(st["conf_pt"], st["new_pt"] or foot, line, self.margin)
            way = "in" if s == self._side(_pt(c["in"]), line) else "out"
            if through and way not in st["done"]:
                st["done"].add(way)
                why = self._same_vehicle(cam, track, way, foot, now, box)
                if why:
                    self.skipped.append((cam, name, way, track, why))
                    del self.skipped[:-200]
                else:
                    out.append((name, way))
            st["side"], st["conf_pt"], st["cand"], st["run"], st["new_pt"] = s, foot, 0, 0, None
        return out

    def prune(self, now: float):
        for k in [k for k, v in self.t.items() if now - v["t"] > self.forget_s]:
            del self.t[k]


def cls(d) -> str:
    """the class in the image file name for one described object"""
    if d["alert"]:
        return BREACH
    if d["outside"]:
        return OUTSIDE_PERSON if d["kind"] == "person" else OUTSIDE_OBJECT
    return ZONE_PERSON if d["kind"] == "person" else ZONE_OBJECT


def classify(label: str, box, zone, frame_w: float, frame_h: float):
    """the file-name class of one detection, or None (not reported)"""
    d = describe(label, box, zone, frame_w, frame_h)
    return cls(d) if d else None


def _segments_cross(a, b, c, d) -> bool:
    s1, s2 = _side_of_segment(c, a, b), _side_of_segment(d, a, b)
    s3, s4 = _side_of_segment(a, c, d), _side_of_segment(b, c, d)
    return s1 * s2 < 0 and s3 * s4 < 0


def line_meets(poly, line) -> bool:
    """the polyline passes through the polygon (a point inside, or a segment crossing an edge)"""
    if any(in_polygon(_pt(p), poly) for p in line):
        return True
    edges = [(_pt(poly[i]), _pt(poly[(i + 1) % len(poly)])) for i in range(len(poly))]
    return any(_segments_cross(_pt(line[i]), _pt(line[i + 1]), a, b) for i in range(len(line) - 1) for a, b in edges)


def clean(zone) -> dict:
    """a zone from the page, checked: fractions 0..1, sane sizes, unique region names; raises ValueError"""
    if not isinstance(zone, dict):
        raise ValueError("zones must be an object")

    def pt(p):
        if not (isinstance(p, (list, tuple)) and len(p) == 2):
            raise ValueError("a point is [x, y]")
        x, y = float(p[0]), float(p[1])
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise ValueError("points are fractions of the frame (0..1)")
        return [round(x, 5), round(y, 5)]

    raw_p = zone.get("perimeters")
    if not raw_p:                                     # zones before 4 Dec 2026: one line + its outside point
        raw_p = [{"points": zone.get("line") or [], "outside": zone.get("outside")}]
    if not isinstance(raw_p, list) or len(raw_p) > MAX_PERIMETERS:
        raise ValueError(f"at most {MAX_PERIMETERS} perimeter lines per camera")
    perims = []
    for q in raw_p:
        if not isinstance(q, dict):
            raise ValueError("a perimeter line is {points, outside}")
        pts = [pt(p) for p in q.get("points") or []]
        if not pts:
            continue
        if len(pts) == 1 or len(pts) > 50:
            raise ValueError("a perimeter line needs 2–50 points")
        perims.append({"points": pts, "outside": pt(q["outside"]) if q.get("outside") else None})
    raw = regions(zone)
    if len(raw) > 40:
        raise ValueError("at most 40 regions per camera")
    rs, seen = [], set()
    for r in raw:
        if not isinstance(r, dict):
            raise ValueError("a region is {name, kind, points}")
        name, kind = str(r.get("name", "")).strip(), r.get("kind")
        if kind == "alert":
            continue                                  # no-go areas: removed 29 Nov 2026 (dropped on the next save)
        if kind not in KINDS:
            raise ValueError("a region is an outside or inside region, a no-detection or watch region, a throw band or a landing zone")
        if not NAME_RE.match(name):
            raise ValueError(f"region name “{name[:40]}”: 1–40 letters, numbers, spaces, dots, dashes")
        if name.lower() in seen:
            raise ValueError(f"two regions are named {name}")
        seen.add(name.lower())
        pts = [pt(p) for p in r.get("points") or []]
        if not 3 <= len(pts) <= 50:
            raise ValueError(f"region {name} needs 3–50 corners")
        reg = {"name": name, "kind": kind, "points": pts}
        if kind in GROUND_KINDS and r.get("ground"):   # the outside / inside area also watched by the landing memory
            reg["ground"] = True
        rs.append(reg)
    for kind, n in MAX_PER_KIND.items():
        if sum(r["kind"] == kind for r in rs) > n:
            raise ValueError(f"at most {n} {'throw bands' if kind == 'band' else 'landing zones'} per camera")
    if sum(1 for r in rs if r["kind"] == "landing" or r.get("ground")) > MAX_GROUND:
        raise ValueError(f"at most {MAX_GROUND} areas watched by the landing memory per camera (landing zones + areas with "
                         "\"watch the ground\")")
    outside_sides(perims, rs)                         # each line's outside side, from the regions along it
    for r in rs:
        if r["kind"] == "band":
            if not perims:
                raise ValueError(f"throw band {r['name']}: draw the perimeter line (the wall top) and its outside side first "
                                 "— a throw is an object crossing it from outside to inside")
            if not any(line_meets(r["points"], q["points"]) for q in perims):
                raise ValueError(f"throw band {r['name']}: the perimeter line must run through the band (the band is the "
                                 "strip just above and below the wall top)")
    raw_c = zone.get("counts") or []
    if not isinstance(raw_c, list) or len(raw_c) > MAX_COUNTS:
        raise ValueError(f"at most {MAX_COUNTS} counting lines per camera")
    counts, cseen = [], set()
    for c in raw_c:
        if not isinstance(c, dict):
            raise ValueError("a counting line is {name, points, in}")
        name = str(c.get("name", "")).strip()
        if not NAME_RE.match(name):
            raise ValueError(f"counting line name “{name[:40]}”: 1–40 letters, numbers, spaces, dots, dashes")
        if name.lower() in cseen:
            raise ValueError(f"two counting lines are named {name}")
        cseen.add(name.lower())
        pts = [pt(p) for p in c.get("points") or []]
        if not 2 <= len(pts) <= 10:
            raise ValueError(f"counting line {name}: 2–10 points")
        if _line_length(pts) < 0.03:
            raise ValueError(f"counting line {name} is too short — draw it across the whole road / gate")
        if not c.get("in"):
            raise ValueError(f"counting line {name}: click the In side")
        inn = pt(c["in"])
        if VehicleCounter._side(inn, pts) == 0 or _dist_to_line(inn, pts) < 0.005:
            raise ValueError(f"counting line {name}: the In point must be beside the line, not on it")
        counts.append({"name": name, "points": pts, "in": inn})
    if perims:
        line, out = perims[0]["points"], perims[0]["outside"]
    else:
        line, out = [], (pt(zone["outside"]) if zone.get("outside") else None)
    return {"line": line, "outside": out, "perimeters": perims, "regions": rs, "counts": counts}


def _beyond(c, line):
    """a point in the frame on the OTHER side of the line from c, or None"""
    a, b = _closest_segment(c, line)
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((c[0] - a[0]) * dx + (c[1] - a[1]) * dy) / L))
    q = (a[0] + t * dx, a[1] + t * dy)
    s_c = _extended_side(c, line)
    for k in (1.0, 0.5, 0.25, 0.1, 0.05, 0.02):
        o = (q[0] + (q[0] - c[0]) * k, q[1] + (q[1] - c[1]) * k)
        if 0 <= o[0] <= 1 and 0 <= o[1] <= 1 and s_c * _extended_side(o, line) < 0:
            return [round(o[0], 5), round(o[1], 5)]
    return None


def _samples(poly):
    """points spread over a region's area (a 16 x 16 grid over its box, those inside it; else its corners)"""
    xs, ys = [p[0] for p in poly], [p[1] for p in poly]
    pts = [(min(xs) + (max(xs) - min(xs)) * (i + 0.5) / 16, min(ys) + (max(ys) - min(ys)) * (j + 0.5) / 16)
           for i in range(16) for j in range(16)]
    return [q for q in pts if in_polygon(q, poly)] or [_pt(p) for p in poly]


def _region_dist(r, line) -> float:
    return min(_dist_to_line(q, line) for q in _samples(r["points"]))


def _alongside(q, line) -> bool:
    """q lies beside the drawn line (its nearest point on the line is not one of the line's two ends)"""
    best, bt, bi = None, 0.0, 0
    for i in range(len(line) - 1):
        a, b = _pt(line[i]), _pt(line[i + 1])
        dx, dy = (b[0] - a[0]) * ASPECT, b[1] - a[1]
        L = dx * dx + dy * dy
        t = 0.0 if L == 0 else max(0.0, min(1.0, (((q[0] - a[0]) * ASPECT) * dx + (q[1] - a[1]) * dy) / L))
        d = ((q[0] - a[0]) * ASPECT - t * dx) ** 2 + (q[1] - a[1] - t * dy) ** 2
        if best is None or d < best:
            best, bt, bi = d, t, i
    closed = _pt(line[0]) == _pt(line[-1])
    return closed or not ((bi == 0 and bt <= 0) or (bi == len(line) - 2 and bt >= 1))


def _side_point(r, line):
    """a point of region r close to the line, on the side where most of the region's area beside the line lies (a region
    may overlap the line, wrap round a curved / round line, or reach past the line's end when shared by two lines), or None"""
    smp = _samples(r["points"])
    side = [q for q in smp if _alongside(q, line)] or smp
    sides = [1 if _extended_side(q, line) > 0 else -1 for q in side if _extended_side(q, line) != 0]
    if not sides:
        return None
    want = sum(sides) >= 0
    cand = sorted((q for q in side if _extended_side(q, line) != 0 and (_extended_side(q, line) > 0) == want),
                  key=lambda q: _dist_to_line(q, line))
    cand = [q for q in cand if _dist_to_line(q, line) > 0.004] or cand
    return [round(cand[0][0], 5), round(cand[0][1], 5)] if cand else None


SHARE_DIST = 0.15        # a region another line owns serves this line too when it reaches this close (frame heights)


def outside_sides(perims, rs):
    """fills in each perimeter line's missing outside side (in place), from the regions drawn along it — a region
    belongs to the line it is nearest to: its own outside region, else the far side of its own inside region, else an
    outside region shared with another line (the nearest, reaching within SHARE_DIST of it), else the far side of such an
    inside region; raises
    ValueError naming the line that has none (4 Dec 2026, several lines per camera — one line: as before)"""
    if not perims:
        return
    outs, ins = [r for r in rs if r["kind"] == "near"], [r for r in rs if r["kind"] == "inside"]
    dist = {id(r): [_region_dist(r, q["points"]) for q in perims] for r in outs + ins}
    owner = {i: min(range(len(perims)), key=lambda k: d[k]) for i, d in dist.items()}
    for k, q in enumerate(perims):
        if q["outside"]:
            continue
        line, got = q["points"], None
        for group, own, far in ((outs, True, False), (ins, True, True), (outs, False, False), (ins, False, True)):
            cands = sorted((r for r in group if (owner[id(r)] == k if own else dist[id(r)][k] <= SHARE_DIST)),
                           key=lambda r: dist[id(r)][k])
            for r in cands:
                sp = _side_point(r, line)
                got = (_beyond(sp, line) if far else sp) if sp else None
                if got:
                    break
            if got:
                break
        if not got:
            raise ValueError(("perimeter line %d: " % (k + 1) if len(perims) > 1 else "") +
                             "draw the outside region (2) along it (or mark the outside side) so the line knows which "
                             "side is outside")
        q["outside"] = got


def keep_team_regions(new: dict, old: dict) -> dict:
    """a zone saved from the client's editor (Alerts → Regions): the team's regions (near / band / landing) and the
    counting lines stay as they were — the client can neither add nor remove them"""
    mine = [r for r in (new.get("regions") or []) if isinstance(r, dict) and r.get("kind") not in TEAM_KINDS]
    team = [r for r in regions(old or {}) if r["kind"] in TEAM_KINDS]
    return {**new, "regions": mine + team, "counts": list((old or {}).get("counts") or [])}


if __name__ == "__main__":                            # python3 zones.py: self-test (used by the install check)
    z = clean({"line": [[0, 0.5], [1, 0.5]], "outside": [0.5, 0.2],
               "regions": [{"name": "Wall top", "kind": "alert", "points": [[0.2, 0.45], [0.8, 0.45], [0.8, 0.55], [0.2, 0.55]]},
                           {"name": "Gate", "kind": "watch", "points": [[0.85, 0.6], [1, 0.6], [1, 1], [0.85, 1]]}]})
    assert [r["name"] for r in z["regions"]] == ["Gate"]                       # an old no-go area is dropped on save
    box = lambda cx, fy: (cx - 20, fy - 100, 40, 100)
    got = [classify("person", box(500, 300), z, 1000, 1000), classify("car", box(500, 300), z, 1000, 1000),
           classify("person", box(500, 800), z, 1000, 1000), classify("person", box(500, 520), z, 1000, 1000),
           classify("person", box(900, 800), z, 1000, 1000), classify("car", box(500, 520), z, 1000, 1000)]
    want = [OUTSIDE_PERSON, None, None, BREACH, ZONE_PERSON, None]    # a person on the line = breach; a car is never a perimeter
                                                                      # object (4 Dec 2026: vehicles are counted, not alerted)
    assert got == want, got
    assert describe("person", box(500, 520), z, 1000, 1000)["regions"] == [CROSSED_REGION]
    old = {"line": [[0, 0.5], [1, 0.5]], "outside": [0.5, 0.2], "alert": [[[0, 0.7], [1, 0.7], [1, 1], [0, 1]]]}
    assert describe("person", box(500, 900), old, 1000, 1000) is None          # an old no-go area means nothing
    assert box_on_line((0.4, 0.3, 0.1, 0.1), [[0, 0.5], [1, 0.5]]) is False and box_on_line((0.4, 0.45, 0.1, 0.1), [[0, 0.5], [1, 0.5]])
    assert box_on_line((0.4, 0.3, 0.1, 0.1), [[0.45, 0.35], [0.9, 0.9]])        # a line point inside the box
    assert describe("person", box(900, 800), z, 1000, 1000)["regions"] == ["Gate"]
    band = {"name": "Band 1", "kind": "band", "points": [[0.1, 0.4], [0.9, 0.4], [0.9, 0.6], [0.1, 0.6]]}
    land = {"name": "Landing 1", "kind": "landing", "points": [[0.1, 0.6], [0.9, 0.6], [0.9, 0.95], [0.1, 0.95]]}
    near = {"name": "Near wall", "kind": "near", "points": [[0, 0.5], [1, 0.5], [1, 0.75], [0, 0.75]]}
    z2 = clean({**z, "regions": z["regions"] + [band, land, near]})
    assert describe("person", box(500, 800), z2, 1000, 1000) is None            # landing / band: not person regions
    assert describe("person", box(500, 700), z2, 1000, 1000)["regions"] == ["Near wall"]
    for bad in ({"line": [], "outside": None, "regions": [band]},                # a band needs the line
                {**z, "regions": [{**band, "points": [[0.1, 0.7], [0.9, 0.7], [0.9, 0.8], [0.1, 0.8]]}]},   # line not in it
                {**z, "regions": [{**band, "name": f"B{i}"} for i in range(5)]}):
        try:
            clean(bad)
            raise AssertionError("not refused: %r" % bad)
        except ValueError:
            pass
    kept = keep_team_regions({**z, "regions": [z["regions"][0], {**band, "name": "Client band"}]}, z2)
    assert [r["name"] for r in kept["regions"]] == ["Gate", "Band 1", "Landing 1", "Near wall"], kept
    land_out = {"name": "Landing out", "kind": "landing", "points": [[0.1, 0.05], [0.9, 0.05], [0.9, 0.4], [0.1, 0.4]]}
    assert region_side(land, z2) == "inside" and region_side(land_out, z2) == "outside" and region_side(land, {}) is None
    zi = {**z, "regions": z["regions"] + [{"name": "Neighbour", "kind": "ignore", "points": [[0.4, 0.1], [0.6, 0.1], [0.6, 0.9], [0.4, 0.9]]}]}
    assert ignored((0.5, 0.5), zi) and not ignored((0.2, 0.5), zi) and describe("person", box(500, 300), zi, 1000, 1000) is None
    d = describe("person", box(500, 700), z2, 1000, 1000)
    assert d["near"] and not describe("person", box(900, 800), z2, 1000, 1000)["near"]   # near-wall flag
    ins = {"name": "Inside", "kind": "inside", "points": [[0, 0.3], [1, 0.3], [1, 0.5], [0, 0.5]]}
    zg = clean({"line": [[0, 0.5], [1, 0.5]], "regions": [{**near, "ground": True}, ins, land]})
    assert [r["name"] for r in ground_regions(zg)] == ["Near wall", "Landing 1"], ground_regions(zg)   # ins: no ground
    assert ground_side(zg["regions"][0], zg) == "outside" and ground_side({**ins, "ground": True}, zg) == "inside"
    assert "ground" not in clean({"line": [], "regions": [{**band, "ground": True}]} if False else {"regions": [{**land, "ground": True}]})["regions"][0]
    z3 = clean({"line": [[0, 0.5], [1, 0.5]], "regions": [near, ins]})                       # no outside point: from the region
    assert z3["outside"][1] > 0.5 and is_outside((0.5, 0.7), z3) and not is_outside((0.5, 0.3), z3), z3["outside"]
    d3 = describe("person", box(500, 400), z3, 1000, 1000)
    assert d3 is None or (not d3["near"] and "Inside" not in d3["regions"])                    # inside: no alert flag
    assert near_wall((0.5, 0.4), z3) and near_wall((0.5, 0.6), z3) and not near_wall((0.5, 0.9), z3)   # thrower: both sides
    zl = {"line": [[0.5, 0.0], [0.5, 1.0]], "outside": [0.1, 0.5]}
    assert near_wall((0.55, 0.5), zl) and near_wall((0.45, 0.9), zl) and not near_wall((0.9, 0.5), zl)   # no near region: by the line
    assert not near_wall((0.52, 0.5), {"line": zl["line"], "outside": zl["outside"], "regions": [near]}) or in_polygon((0.52, 0.5), near["points"])
    assert not near_wall((0.5, 0.5), {})
    # crossing: outside 3x, then inside 3x → one crossing; jitter on the line is none; inside first is none
    lc = LineCrossing(need=3)
    o, i = (0.5, 0.3), (0.5, 0.7)
    seq = [lc.update("c", 7, p, z, t) for t, p in enumerate([o, o, o, i, i, i, i, i])]
    assert seq == [False] * 5 + [True, False, False], seq
    lc = LineCrossing(need=3)                                                   # wobbling on the line: never
    assert not any(lc.update("c", 8, p, z, t) for t, p in enumerate([o, i, o, i, o, i, i, o, i]))
    lc = LineCrossing(need=3)                                                   # inside → outside (leaving): never
    assert not any(lc.update("c", 9, p, z, t) for t, p in enumerate([i, i, i, o, o, o, o]))
    lc = LineCrossing(need=3)                                                   # outside, back out half-way, then in
    assert [lc.update("c", 1, p, z, t) for t, p in enumerate([o, o, o, i, o, o, o, i, i, i])][-1] is True
    assert not lc.update("c", None, i, z, 0) and not LineCrossing().update("c", 1, i, {"line": []}, 0)   # no track / line
    lc.prune(100.0); assert not lc.t
    zc = {**z, "regions": [{"name": "Neighbour", "kind": "ignore", "points": [[0.4, 0.0], [0.6, 0.0], [0.6, 1.0], [0.4, 1.0]]}]}
    lc = LineCrossing(need=3)                                                   # crossing inside a no-detection region: never
    assert not any(lc.update("c", 2, p, zc, t) for t, p in enumerate([o, o, o, i, i, i, i]))
    # several perimeter lines (4 Dec 2026): two walls, outside to the left of the left one and right of the right one
    L1, L2 = [[0.3, 0.1], [0.3, 0.9]], [[0.7, 0.1], [0.7, 0.9]]
    o1 = {"name": "Outside L", "kind": "near", "points": [[0.05, 0.2], [0.28, 0.2], [0.28, 0.8], [0.05, 0.8]]}
    o2 = {"name": "Outside R", "kind": "near", "points": [[0.72, 0.2], [0.95, 0.2], [0.95, 0.8], [0.72, 0.8]]}
    i2 = {"name": "Inside R", "kind": "inside", "points": [[0.55, 0.2], [0.68, 0.2], [0.68, 0.8], [0.55, 0.8]]}
    zm = clean({"perimeters": [{"points": L1}, {"points": L2}], "regions": [o2, o1]})
    assert zm["line"] == L1 and zm["outside"][0] < 0.3 and zm["perimeters"][1]["outside"][0] > 0.7, zm
    assert is_outside((0.1, 0.5), zm) and is_outside((0.9, 0.5), zm) and not is_outside((0.5, 0.5), zm)
    assert classify("person", box(900, 600), zm, 1000, 1000) == OUTSIDE_PERSON and classify("person", box(500, 600), zm, 1000, 1000) is None
    assert describe("person", box(700, 600), zm, 1000, 1000)["alert"]                      # on the second line: climbing
    assert region_side({"name": "x", "kind": "landing", "points": [[0.75, 0.3], [0.9, 0.3], [0.9, 0.6], [0.75, 0.6]]}, zm) == "outside"
    lc = LineCrossing(need=3)                                                   # over the second wall, from outside in
    assert [lc.update("c", 3, p, zm, t) for t, p in enumerate([(0.9, 0.5)] * 3 + [(0.6, 0.5)] * 3)][-1] is True
    # 5 Dec 2026: with an inside region, only feet in it complete a crossing; feet on the line never count
    zg = {"line": [[0.0, 0.5], [1.0, 0.5]], "outside": [0.5, 0.2],
          "regions": [{"name": "Inside gate", "kind": "inside", "points": [[0.0, 0.8], [1.0, 0.8], [1.0, 1.0], [0.0, 1.0]]}]}
    lc = LineCrossing(need=3)                                                   # behind the gate, box bottom on the line
    assert not any(lc.update("c", 4, p, zg, t) for t, p in enumerate([(0.3, 0.45)] * 3 + [(0.3, 0.51), (0.3, 0.49)] * 5 + [(0.3, 0.6)] * 5))
    lc = LineCrossing(need=3)                                                   # climbed over and landed on the inside ground
    assert [lc.update("c", 5, p, zg, t) for t, p in enumerate([(0.3, 0.4)] * 3 + [(0.3, 0.6)] * 4 + [(0.3, 0.9)] * 3)][-1] is True
    lc = LineCrossing(need=3)                                                   # no inside region: clear of the line only
    zn = {"line": zg["line"], "outside": zg["outside"]}
    assert not any(lc.update("c", 6, p, zn, t) for t, p in enumerate([(0.3, 0.45)] * 3 + [(0.3, 0.51)] * 5))
    assert [lc.update("c", 6, p, zn, t) for t, p in enumerate([(0.3, 0.6)] * 3)][-1] is True
    zi2 = clean({"perimeters": [{"points": L1}, {"points": L2}], "regions": [o1, i2]})      # line 2: only an inside region
    assert zi2["perimeters"][1]["outside"][0] > 0.7 and is_outside((0.9, 0.5), zi2) and not is_outside((0.6, 0.5), zi2)
    try:
        clean({"perimeters": [{"points": L1}, {"points": L2}], "regions": [o1]})          # line 2: no side at all
        raise AssertionError("not refused")
    except ValueError as e:
        assert str(e).startswith("perimeter line 2:"), e
    try:
        clean({"line": L1, "regions": []})                                               # one line, no side: as before
        raise AssertionError("not refused")
    except ValueError as e:
        assert str(e).startswith("draw the outside region"), e
    assert clean({"perimeters": [{"points": L1}, {"points": L2}], "regions": [o1, o2]}) == \
        clean({**zm, "regions": [o1, o2]}) | {}                                          # saved again: the same
    assert perimeters({"line": L1, "outside": [0.1, 0.5]}) == [{"points": L1, "outside": [0.1, 0.5]}]   # old zones
    bandR = {"name": "Band R", "kind": "band", "points": [[0.65, 0.2], [0.75, 0.2], [0.75, 0.8], [0.65, 0.8]]}
    assert clean({**zm, "regions": [o1, o2, bandR]})                                       # a band on the second line
    # one outside region shared by two lines: a corner, walls along y = 0.5 (x < 0.5) and x = 0.5 (y > 0.5), outside = top right
    C1, C2 = [[0.05, 0.5], [0.5, 0.5]], [[0.5, 0.5], [0.5, 0.95]]
    corner = {"name": "Outside corner", "kind": "near", "points": [[0.05, 0.3], [0.9, 0.3], [0.9, 0.95], [0.55, 0.95], [0.55, 0.45], [0.05, 0.45]]}
    zs = clean({"perimeters": [{"points": C1}, {"points": C2}], "regions": [corner]})
    assert is_outside((0.3, 0.4), zs) and is_outside((0.7, 0.8), zs) and not is_outside((0.3, 0.7), zs), zs["perimeters"]
    # a round perimeter (a closed polyline, 24 points) with an outside ring that overlaps the line a little
    import math as _m
    circ = [[round(0.5 + 0.2 * _m.cos(2 * _m.pi * k / 24) * 9 / 16, 5), round(0.5 + 0.2 * _m.sin(2 * _m.pi * k / 24), 5)] for k in range(25)]
    arc = lambda rad, ks: [[round(0.5 + rad * _m.cos(_m.pi * (1 + k / 12)) * 9 / 16, 5), round(0.5 + rad * _m.sin(_m.pi * (1 + k / 12)), 5)] for k in ks]
    ring = {"name": "Ring", "kind": "near", "points": arc(0.3, range(13)) + arc(0.18, range(12, -1, -1))}   # the top half, over the line
    zr = clean({"perimeters": [{"points": circ}], "regions": [ring]})
    assert not is_outside((0.5, 0.5), zr) and is_outside((0.5, 0.05), zr) and is_outside((0.05, 0.5), zr) and is_outside((0.95, 0.9), zr), zr["outside"]
    straddle = {"name": "Sloppy", "kind": "near", "points": [[0, 0.45], [1, 0.45], [1, 0.1], [0, 0.1]]}   # over the line a bit
    zst = clean({"line": [[0, 0.5], [1, 0.5]], "regions": [{**straddle, "points": [[0, 0.55], [1, 0.55], [1, 0.1], [0, 0.1]]}]})
    assert is_outside((0.5, 0.2), zst) and not is_outside((0.5, 0.8), zst), zst["outside"]
    # many regions + counting lines + a band, all overlapping one another and the lines: saved, nothing refused
    many = [{"name": f"Out {k}", "kind": "near", "points": [[0.1 * k, 0.1], [0.1 * k + 0.15, 0.1], [0.1 * k + 0.15, 0.49], [0.1 * k, 0.49]]} for k in range(4)] + \
           [{"name": f"In {k}", "kind": "inside", "points": [[0.1 * k, 0.51], [0.1 * k + 0.15, 0.51], [0.1 * k + 0.15, 0.9], [0.1 * k, 0.9]]} for k in range(4)]
    cnt = [{"name": f"Gate {k}", "points": [[0.2 + 0.2 * k, 0.2], [0.2 + 0.2 * k, 0.8]], "in": [0.25 + 0.2 * k, 0.5]} for k in range(4)]
    zz = clean({"perimeters": [{"points": [[0, 0.5], [1, 0.5]]}, {"points": [[0, 0.52], [1, 0.48]]}],
                "regions": many + [{**band, "points": [[0.1, 0.4], [0.9, 0.4], [0.9, 0.6], [0.1, 0.6]]}], "counts": cnt})
    assert len(zz["regions"]) == 9 and len(zz["counts"]) == 4 and all(_extended_side(q["outside"], q["points"]) * _extended_side((0.5, 0.2), q["points"]) > 0 for q in zz["perimeters"]), zz["perimeters"]
    assert is_outside((0.5, 0.3), zz) and not is_outside((0.5, 0.7), zz)
    # climbing (5 Dec 2026): Fix A — the line through the lower part of the box (legs / hips), not the head / chest
    H_ = [[0, 0.5], [1, 0.5]]
    walker = (0.45, 0.4, 0.05, 0.4)                                            # feet at 0.8: the line across the chest
    assert box_on_line(walker, H_) and not climb_on_line(walker, H_)            # (was a climber before)
    assert climb_on_line((0.45, 0.25, 0.05, 0.35), H_)                          # line at 71 % of the box: the hips
    assert not climb_on_line((0.45, 0.32, 0.05, 0.18), H_)                      # box ENDING at the wall top: behind it, legs
                                                                                # hidden (5 Dec 2026: 17 false alerts) — or
                                                                                # standing on it: the same picture, no longer counted
    assert not climb_on_line((0.45, 0.45, 0.05, 0.4), H_)                       # line at 12 %: hanging on by the hands
    assert describe("person", (450, 400, 50, 400), z, 1000, 1000) is None       # walking through the gate: nothing
    V_ = [[0.5, 0.0], [0.5, 1.0]]                                               # near-vertical (a pillar edge)
    assert not climb_on_line((0.48, 0.4, 0.1, 0.3), V_)                         # beside it, the box edge over it: no
    assert climb_on_line((0.46, 0.4, 0.08, 0.3), V_)                            # straddling it: yes
    D_ = [[0.78, 0.13], [0.99, 0.54]]                                           # the road-side camera's 50° wall top
    assert climb_on_line((0.84, 0.18, 0.05, 0.16), D_) and box_on_line((0.83, 0.28, 0.04, 0.12), D_) and \
        not climb_on_line((0.83, 0.28, 0.04, 0.12), D_)                        # straddling it: yes; only the head: no
    assert not climb_on_line((0.86, 0.19, 0.04, 0.12), D_)                      # feet at the wall top: behind the wall
    zv = {"line": V_, "outside": [0.9, 0.5]}
    assert describe("person", (480, 400, 100, 300), zv, 1000, 1000)["alert"] is False
    # the pipeline's verdict wins: climbing=False → no breach even on the line, True → breach; a Boundry-object model:
    d_on = describe("person", (450, 250, 50, 350), z, 1000, 1000)
    assert d_on["alert"] and CROSSED_REGION in d_on["regions"]
    d_wait = describe("person", (450, 250, 50, 350), z, 1000, 1000, climbing=False)
    assert d_wait is None or (not d_wait["alert"] and CROSSED_REGION not in d_wait["regions"]), d_wait
    assert describe("person", (450, 250, 50, 350), z, 1000, 1000, climbing=True)["alert"]
    assert describe(BREACH, (450, 600, 50, 100), z, 1000, 1000, climbing=False)["alert"]   # the model's own label stands
    assert not climb_pose("car", (450, 250, 50, 350), z, 1000, 1000) and not climb_pose(OUTSIDE_PERSON, (450, 250, 50, 350), z, 1000, 1000)
    assert not climb_pose("person", (450, 250, 50, 350), {**z, "regions": [{"name": "N", "kind": "ignore",
                          "points": [[0.4, 0.4], [0.6, 0.4], [0.6, 0.7], [0.4, 0.7]]}]}, 1000, 1000)   # no-detection region
    # Fix B — ClimbHold: 15 frames a second; on the line 1 s (walking past) → never; 3 s (climbing) → from 2 s on
    ch = ClimbHold()
    assert not any(ch.update("c", 5, True, (0.5, 0.5), k / 15) for k in range(15))
    assert not any(ch.update("c", 5, False, (0.5, 0.6), 1 + k / 15) for k in range(15))     # walked on
    got = [ch.update("c", 6, True, (0.5, 0.5), k / 15) for k in range(45)]
    assert not any(got[:30]) and all(got[30:]), got.index(True)
    ch = ClimbHold()                                                            # a 0.4 s gap (missed frames): one run
    ts = [k / 15 for k in range(15)] + [1.4 + k / 15 for k in range(12)]
    assert [ch.update("c", 7, True, (0.5, 0.5), t) for t in ts][-1] is True
    ch = ClimbHold()                                                            # off the line for 1 s: starts again
    ts = [k / 15 for k in range(15)] + [2.0 + k / 15 for k in range(15)]
    assert not any(ch.update("c", 8, True, (0.5, 0.5), t) for t in ts)
    ch = ClimbHold()                                                            # off-line frames in between (< gap): one run
    seq = [(k / 15, k % 4 != 3) for k in range(42)]
    assert [ch.update("c", 9, on, (0.5, 0.5), t) for t, on in seq][-1] is True
    ch = ClimbHold(hold_s=1.0)                                                  # configurable
    assert [ch.update("c", 1, True, (0.5, 0.5), k / 15) for k in range(16)][-1] is True
    # no track id: followed by place — a climber still alerts; two people far apart are two runs; bounded
    ch = ClimbHold()
    assert [ch.update("c", None, True, (0.5 + 0.001 * k, 0.5), k / 15) for k in range(31)][-1] is True
    ch = ClimbHold()
    alt = [ch.update("c", None, True, (0.2 if k % 2 else 0.8, 0.5), k / 15) for k in range(31)]
    assert alt[-1] is True and sum(1 for k in ch.t if isinstance(k[1], tuple)) == 2
    ch = ClimbHold(max_anon=4)
    for k in range(20):
        ch.update("c", None, True, (0.04 * k, 0.5), 0.0)
    assert len(ch.t) == 4
    assert not ch.update("c", None, False, (0.5, 0.5), 0) and len(ch.t) == 4   # off the line, no id: nothing kept
    for k in range(100):
        ch.update("c", k, True, (0.5, 0.5), float(k))
    ch.prune(200.0); assert not ch.t
    # a rider is no climber (5 Dec 2026): a person box mostly on a vehicle box; a pedestrian beside a car is still a person
    bike = (1080, 700, 180, 180)                                                # the motorbike at the gate opening
    assert on_vehicle((1090, 650, 140, 230), [bike])                            # the rider sitting on it
    assert not on_vehicle((1400, 600, 60, 250), [bike])                         # a person 1 m away
    assert not on_vehicle((1090, 650, 140, 230), [])                            # no vehicle in the frame
    assert not on_vehicle((1295, 600, 60, 250), [bike])                         # walking just past its back wheel
    print("zones self-test ok")
