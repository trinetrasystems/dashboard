"""Trinetra Perimeter — gate open / closed check (5 Dec 2026, the user).

A camera's zone can hold "gate" regions (drawn by the Trinetra team on the DeepStream page): the place where a gate
(a sliding panel, a gate leaf) stands when it is CLOSED. While a gate is OPEN, people and vehicles pass through it on
purpose — the perimeter line segments and the throw band it covers raise nothing then (no climbing, no crossing, no
throw on those segments). Everything else (other segments, other cameras, loitering, objects) is unchanged.

How a gate's state is found — every snapshot (2 s), from the 960x540 picture:
  · reference pictures per gate and state (data/ds/gates/<camera>/<gate>/<closed|open>/*.png, whole 960x540 grey
    frames; an optional <name>.mask.png marks pixels to leave out, e.g. drawings on a seed picture);
  · the gate area's EDGES (Sobel magnitude, so sun / shade change it little) are compared with each reference by
    normalised correlation, leaving out people / vehicles the detector boxed there (they cover the gate, they are not
    the gate) → best "closed" score and best "open" score;
  · OPEN only when the open pictures clearly match (≥ MATCH) and clearly better than the closed ones (by MARGIN), three
    checks in a row (≈ 6 s). Anything unsure (covered, dark, a new light) counts as CLOSED: the check can only ever
    silence alerts when it is sure the gate is open — never hide a climber on a closed gate.
  · OPEN → CLOSED at once on a sure "closed"; after OPEN_UNSURE_S of unsure checks as well. The segments stay silent
    GRACE_S more after it closed (people walking in while it closes).
  · it keeps learning: a sure state whose best match is below LEARN_BELOW (another light: noon, evening, night) and no
    box on the gate → that picture is added as a reference (at most one per LEARN_EVERY_S per state, MAX_REFS kept;
    the seed pictures always stay).
"""
import os
import re
import time

import cv2
import numpy as np

import zones as Z

W, H = 960, 540
MATCH = 0.45            # a state's best correlation must be at least this …
MARGIN = 0.15           # … and this much better than the other state's
OPEN_VOTES = 3          # sure "open" checks in a row before the gate counts as open
OPEN_UNSURE_S = 10.0    # open, then unsure this long → closed (fail-safe)
GRACE_S = 15.0          # silent this long after it closed
MIN_VISIBLE = 0.5       # at least this share of the gate area not covered by a box, else unsure
LEARN_BELOW, LEARN_EVERY_S, MAX_REFS = 0.85, 1800.0, 16
LEAN_OPEN = 0.10        # (6 Dec 2026, F6) not sure either way, but the open pictures match this much better: "looks open"
LEAN_CHECKS = 2         # … on this many checks in a row (measured 6 Dec: a closed main gate leans -0.19 … -0.78 on every
                        # check of 4 recordings; open / partly open +0.07 … +0.21)
LEARN_MARGIN = {"open": 0.30, "closed": 0.15}   # a wrong OPEN picture would silence alerts: learnt only when very sure


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "gate").lower()).strip("-") or "gate"


def edges(gray):
    g = cv2.GaussianBlur(gray, (3, 3), 0).astype(np.float32)
    return cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3))


def poly_mask(points, w=W, h=H):
    m = np.zeros((h, w), np.uint8)
    cv2.fillPoly(m, [np.array([(int(p[0] * w), int(p[1] * h)) for p in points], np.int32)], 255)
    return m


def ncc(a, b, m) -> float:
    a, b = a[m], b[m]
    if a.size < 30:
        return 0.0
    a = a - a.mean(); b = b - b.mean()
    d = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / d) if d > 1e-6 else 0.0


def overlay_mask(bgr):
    """seed pictures taken from alert images: the yellow perimeter line / marks drawn on them → left out (255 = use)"""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    drawn = ((hsv[..., 0] >= 15) & (hsv[..., 0] <= 35) & (hsv[..., 1] > 150) & (hsv[..., 2] > 150)).astype(np.uint8) * 255
    return cv2.bitwise_not(cv2.dilate(drawn, np.ones((7, 7), np.uint8)))


class Ref:
    def __init__(self, path):
        self.path = path
        g = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if g is None:
            raise ValueError(path)
        if g.shape != (H, W):
            g = cv2.resize(g, (W, H), interpolation=cv2.INTER_AREA)
        self.e = edges(g)
        mp = path[:-4] + ".mask.png"
        mk = cv2.imread(mp, cv2.IMREAD_GRAYSCALE) if os.path.isfile(mp) else None
        self.mask = (cv2.resize(mk, (W, H), interpolation=cv2.INTER_NEAREST) > 127) if mk is not None else None
        self.seed = os.path.basename(path).startswith("seed")


class Gate:
    def __init__(self, cam, region, root):
        self.name, self.points = region["name"], region["points"]
        self.dir = os.path.join(root, cam, slug(self.name))
        self.m = poly_mask(self.points) > 0
        self.refs = {"closed": [], "open": []}
        self.load()
        self.open, self.votes, self.last_open, self.unsure_since = False, 0, -1e9, None
        self.unconfirmed = False           # (6 Dec 2026, alert #105) closed only by the "unsure" fallback, not seen closed
        self.s_open = self.s_closed = None
        self.seen_closed = -1e9            # (6 Dec 2026, F6) the last check that was SURE the gate is closed
        self.lean_n = 0                    # (F6) checks in a row leaning open by LEAN_OPEN
        self.learned = {"closed": 0.0, "open": 0.0}
        self.why = "starting"

    def load(self):
        for st in ("closed", "open"):
            d = os.path.join(self.dir, st)
            rs = []
            if os.path.isdir(d):
                for f in sorted(os.listdir(d)):
                    if f.endswith(".png") and not f.endswith(".mask.png"):
                        try:
                            rs.append(Ref(os.path.join(d, f)))
                        except Exception:
                            pass
            self.refs[st] = rs

    def score(self, e, m, st):
        best = None
        for r in self.refs[st]:
            mm = m if r.mask is None else (m & r.mask)
            if mm.sum() < 0.3 * self.m.sum():
                continue
            s = ncc(e, r.e, mm)
            best = s if best is None else max(best, s)
        return best

    def check(self, gray, e, boxes, now):
        """gray 960x540 + its edges e, boxes (l, t, w, h) in 960x540 pixels → a log line when the state changed, else None"""
        m = self.m.copy()
        on_gate = False
        for (l, t, w, h) in boxes or ():
            y0, y1, x0, x1 = max(0, int(t)), max(0, int(t + h)), max(0, int(l)), max(0, int(l + w))
            on_gate = on_gate or bool(self.m[y0:y1, x0:x1].any())
            m[y0:y1, x0:x1] = False
        covered = m.sum() < MIN_VISIBLE * self.m.sum()
        sc = None if covered else self.score(e, m, "closed")
        so = None if covered else self.score(e, m, "open")
        self.s_closed, self.s_open = sc, so
        self.lean_n = self.lean_n + 1 if (so is not None and sc is not None and so - sc >= LEAN_OPEN) else 0
        sure_open = so is not None and so >= MATCH and so - (sc if sc is not None else -1) >= MARGIN
        sure_closed = sc is not None and sc >= MATCH and sc - (so if so is not None else -1) >= MARGIN
        was = self.open
        if sure_closed:
            self.seen_closed = now
            self.unconfirmed = False       # seen closed again (seen open: cleared once it counts as open, below)
        if sure_open:
            self.votes += 1; self.unsure_since = None
            if not self.open and self.votes >= OPEN_VOTES:
                self.open, self.why = True, f"open {so:.2f} / closed {sc if sc is not None else 0:.2f}"
        else:
            self.votes = 0
            if self.open:
                if sure_closed:
                    self.open, self.why = False, f"closed {sc:.2f} / open {so if so is not None else 0:.2f}"
                else:
                    self.unsure_since = self.unsure_since or now
                    if now - self.unsure_since >= OPEN_UNSURE_S:
                        self.open, self.why = False, "unsure for 10 s (covered / other light): counted as closed"
                        self.unconfirmed = True
        if self.open:
            self.last_open = now
            self.unconfirmed = False
        if not on_gate:
            self.learn(gray, now, "open" if sure_open else "closed" if sure_closed else None, so, sc)
        return (f"{self.name} {'OPEN' if self.open else 'CLOSED'} ({self.why})") if self.open != was else None

    def learn(self, gray, now, st, so, sc):
        if st is None:
            return
        best, other = (so, sc) if st == "open" else (sc, so)
        if best is None or best >= LEARN_BELOW or best - (other if other is not None else -1) < LEARN_MARGIN[st]:
            return
        if now - self.learned[st] < LEARN_EVERY_S:
            return
        self.learned[st] = now
        d = os.path.join(self.dir, st)
        try:
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, time.strftime("learn_%Y%m%d-%H%M%S.png"))
            cv2.imwrite(p, gray)
            self.refs[st].append(Ref(p))
            learned = [r for r in self.refs[st] if not r.seed]
            while len(self.refs[st]) > MAX_REFS and learned:
                old = learned.pop(0)
                self.refs[st].remove(old)
                try:
                    os.remove(old.path)
                except OSError:
                    pass
        except Exception:
            pass

    def silent(self, now) -> bool:
        return self.open or now - self.last_open < GRACE_S

    def state(self, now) -> dict:
        return {"open": self.open, "silent": self.silent(now), "unconfirmed": self.unconfirmed,
                "refs": {k: len(v) for k, v in self.refs.items()},
                "s_open": None if self.s_open is None else round(self.s_open, 2),
                "s_closed": None if self.s_closed is None else round(self.s_closed, 2)}


class GateMonitor:
    """every camera's gates; built again when the camera's zone changes"""

    def __init__(self, root):
        self.root = root
        self.cams = {}                     # camera → (zone signature, [Gate], {gate name: {(perimeter, segment)}})

    def _get(self, cam, zone):
        gs = [r for r in Z.regions(zone or {}) if r["kind"] == "gate"]
        sig = repr((gs, (zone or {}).get("perimeters")))
        c = self.cams.get(cam)
        if not c or c[0] != sig:
            old = {g.name: g for g in (c[1] if c else [])}
            gates = []
            for r in gs:
                g = Gate(cam, r, self.root)
                o = old.get(g.name)
                if o is not None:          # the same gate redrawn: keep its state
                    g.open, g.last_open, g.votes, g.unconfirmed = o.open, o.last_open, o.votes, o.unconfirmed
                gates.append(g)
            c = (sig, gates, Z.gate_segments(zone or {}))
            self.cams[cam] = c
        return c

    def has(self, cam, zone) -> bool:
        return any(r["kind"] == "gate" for r in Z.regions(zone or {}))

    def check(self, cam, zone, gray, boxes, now) -> list:
        _s, gates, _m = self._get(cam, zone)
        out = []
        e = edges(gray) if gates else None
        for g in gates:
            ln = g.check(gray, e, boxes, now)
            if ln:
                out.append(ln)
        return out

    def off(self, cam, zone, now) -> dict:
        """{(perimeter index, segment index): gate name}: the segments silenced now (those of open gates + grace)"""
        _s, gates, segs = self._get(cam, zone)
        off = {}
        for g in gates:
            if g.silent(now):
                for k in segs.get(g.name, ()):
                    off[k] = g.name
        return off

    def gate_at(self, cam, zone, seg):
        """the gate whose segments include seg = (perimeter index, segment index), else None"""
        _s, _gates, segs = self._get(cam, zone)
        return next((n for n, ss in segs.items() if seg in ss), None)

    def unconfirmed(self, cam, zone, name) -> bool:
        """the gate counts as closed only because it was covered / unsure after being open (not seen closed since)"""
        try:
            _s, gates, _m = self._get(cam, zone)
            return any(g.name == name and not g.open and g.unconfirmed for g in gates)
        except Exception:
            return False

    def looks(self, cam, zone, name, since) -> str:
        """(6 Dec 2026, F6 — alert #113: the main gate stood fully open in a light its open pictures did not cover; every
        check was unsure, LEANING open (open 0.34 / closed 0.15), and unsure counts as closed, so a man on the road beyond
        the opening was "climbing") how the gate looked since `since`: "closed" = seen closed for sure since then,
        "open" = open, or LEAN_CHECKS checks in a row lean open by LEAN_OPEN, else "unsure" (covered / dark / another light)"""
        try:
            _s, gates, _m = self._get(cam, zone)
            for g in gates:
                if g.name != name:
                    continue
                if g.open:
                    return "open"
                if g.seen_closed >= since:
                    return "closed"
                if g.lean_n >= LEAN_CHECKS:
                    return "open"
                return "unsure"
        except Exception:
            pass
        return "closed"                    # unknown gate / failure: as before (written after the hold)

    def states(self, cam, zone, now) -> dict:
        _s, gates, segs = self._get(cam, zone)
        return {g.name: {**g.state(now), "segments": len(segs.get(g.name, ()))} for g in gates}

    def reload(self):
        for _s, gates, _m in self.cams.values():
            for g in gates:
                g.load()
