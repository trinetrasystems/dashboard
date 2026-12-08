#!/usr/bin/env python3
"""Tests of the vehicle counting (zones.VehicleCounter, the counting lines in zones.clean, vehicles in describe).
    python3 test_vehicle_count.py        (no GPU, no DeepStream: pure logic)"""
import os, random, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zones as Z

H = {"name": "Gate", "points": [[0.2, 0.5], [0.8, 0.5]], "in": [0.5, 0.8]}          # horizontal; In = downwards
ZONE = {"line": [], "outside": None, "regions": [], "counts": [H]}
FAILS = []


def check(name, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"   got {got!r}, want {want!r}"))
    if not ok:
        FAILS.append(name)


def run(points, zone=ZONE, cam="c", track=1, dt=0.1, vc=None, t0=0.0):
    vc = vc or Z.VehicleCounter()
    out = []
    for i, p in enumerate(points):
        out += vc.update(cam, track, p, zone, t0 + i * dt)
    return out, vc


def path(x0, y0, x1, y1, n):
    return [(x0 + (x1 - x0) * i / (n - 1), y0 + (y1 - y0) * i / (n - 1)) for i in range(n)]


# ── basic crossings ─────────────────────────────────────────────────────────
check("straight in (down across the line)", run(path(0.5, 0.2, 0.5, 0.9, 30))[0], [("Gate", "in")])
check("straight out (up across the line)", run(path(0.5, 0.9, 0.5, 0.2, 30))[0], [("Gate", "out")])
check("parked above the line: nothing", run([(0.5, 0.3)] * 50)[0], [])
check("moves along the line, never across", run(path(0.25, 0.4, 0.75, 0.4, 40))[0], [])

# ── jitter / stop on the line ────────────────────────────────────────────────
check("wobble inside the dead band", run([(0.5, 0.5 + (0.006 if i % 2 else -0.006)) for i in range(60)])[0], [])
check("flip across the line every frame (detector jitter)", run([(0.5, 0.3)] * 5 + [(0.5, 0.47 if i % 2 else 0.53) for i in range(40)])[0], [])
check("flip every 2 frames (still < need 3)", run([(0.5, 0.3)] * 5 + [(0.5, 0.45 if (i // 2) % 2 else 0.55) for i in range(40)])[0], [])
check("drives up to the line, stops on it, backs off", run(path(0.5, 0.2, 0.5, 0.5, 15) + [(0.5, 0.5)] * 30 + path(0.5, 0.5, 0.5, 0.2, 15))[0], [])
check("bumper 2 % over the line, then back", run(path(0.5, 0.2, 0.5, 0.52, 15) + [(0.5, 0.52)] * 10 + path(0.5, 0.52, 0.5, 0.2, 15))[0], [])

# ── U-turn, repeated passes ──────────────────────────────────────────────────
# (6 Dec 2026, one vehicle = one count) back within track_s (30 s): the same vehicle — a truck cut off at the picture's
# edge flips in → out in 1 s; a real U-turn after a stay counts both ways
check("in, then out again 2 s later: one count", run(path(0.5, 0.2, 0.5, 0.9, 20) + path(0.5, 0.9, 0.5, 0.2, 20))[0], [("Gate", "in")])
check("same track back and forth 3 times: one count",
      run((path(0.5, 0.2, 0.5, 0.9, 15) + path(0.5, 0.9, 0.5, 0.2, 15)) * 3)[0], [("Gate", "in")])
check("U-turn after a 40 s stay: in + out",
      run(path(0.5, 0.2, 0.5, 0.9, 20) + [(0.5, 0.9)] * 400 + path(0.5, 0.9, 0.5, 0.2, 20))[0], [("Gate", "in"), ("Gate", "out")])

# ── line ends ────────────────────────────────────────────────────────────────
check("passes beyond the line's end: nothing", run(path(0.95, 0.2, 0.95, 0.9, 30))[0], [])
check("passes just inside the margin at the end", run(path(0.81, 0.2, 0.81, 0.9, 30))[0], [("Gate", "in")])
check("diagonal path through the line", run(path(0.1, 0.1, 0.7, 0.9, 40))[0], [("Gate", "in")])

# ── track starts ─────────────────────────────────────────────────────────────
check("first seen already past the line: nothing", run(path(0.5, 0.6, 0.5, 0.95, 20))[0], [])
check("only 2 frames after the line (< need): nothing", run(path(0.5, 0.2, 0.5, 0.45, 10) + [(0.5, 0.56), (0.5, 0.6)])[0], [])
check("no track id: nothing", Z.VehicleCounter().update("c", None, (0.5, 0.9), ZONE, 0), [])
check("camera without counting lines: nothing", run(path(0.5, 0.2, 0.5, 0.9, 30), zone={"line": [], "regions": []})[0], [])

# ── tracker id switch at the line ────────────────────────────────────────────
vc = Z.VehicleCounter()
o1, _ = run(path(0.5, 0.2, 0.5, 0.48, 10), track=1, vc=vc)
o2, _ = run(path(0.5, 0.52, 0.5, 0.9, 10), track=2, vc=vc, t0=1.3)          # new id 0.4 s after the old one was lost
check("id switch at the line: the new id takes over → one in", o1 + o2, [("Gate", "in")])
vc = Z.VehicleCounter()
o1, _ = run(path(0.5, 0.2, 0.5, 0.46, 10), track=1, vc=vc)
o2, _ = run(path(0.2, 0.7, 0.2, 0.9, 10), track=2, vc=vc, t0=1.3)          # a different vehicle far away
check("a new vehicle far from a lost one: not linked", o1 + o2, [])
vc = Z.VehicleCounter()
o1, _ = run(path(0.5, 0.2, 0.5, 0.46, 10), track=1, vc=vc)
o2, _ = run(path(0.5, 0.56, 0.5, 0.9, 10), track=2, vc=vc, t0=5.0)          # 4 s later: too long ago
check("lost too long ago: not linked", o1 + o2, [])

# ── two lines, cameras, regions ──────────────────────────────────────────────
V = {"name": "Side", "points": [[0.6, 0.1], [0.6, 0.95]], "in": [0.9, 0.5]}       # vertical; In = right
Z2 = {**ZONE, "counts": [H, V]}
check("two lines: a path through both = one vehicle", run(path(0.4, 0.2, 0.8, 0.9, 40), zone=Z2)[0], [("Gate", "in")])
check("vertical line, right to left = out", run(path(0.9, 0.3, 0.3, 0.3, 30), zone=Z2)[0], [("Side", "out")])
vc = Z.VehicleCounter()
a, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="gate", track=7, vc=vc)
b, _ = run(path(0.5, 0.9, 0.5, 0.2, 30), cam="road", track=7, vc=vc)         # the same track number on another camera
check("same track id on two cameras: counted apart", a + b, [("Gate", "in"), ("Gate", "out")])
# one vehicle = one count across cameras (road camera, then gate camera seconds later)
vc = Z.VehicleCounter()
a, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="road", track=5, vc=vc)
b, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="gate", track=9, vc=vc, t0=8.0)
check("road camera in, gate camera in 8 s later: one in", a + b, [("Gate", "in")])
check("…the gate camera's count is logged as skipped", [x[0] for x in vc.skipped], ["gate"])
c, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="gate", track=11, vc=vc, t0=60.0)
check("a vehicle a minute later: counted", c, [("Gate", "in")])
vc = Z.VehicleCounter()                                              # two vehicles in a row: each camera sees both
r1, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="road", track=1, vc=vc, t0=0.0)
r2, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="road", track=2, vc=vc, t0=5.0)
g1, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="gate", track=3, vc=vc, t0=6.0)
g2, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="gate", track=4, vc=vc, t0=11.0)
check("two vehicles in a row on both cameras: two in", r1 + r2 + g1 + g2, [("Gate", "in"), ("Gate", "in")])
vc = Z.VehicleCounter()
a, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="road", track=5, vc=vc)
b, _ = run(path(0.5, 0.9, 0.5, 0.2, 30), cam="gate", track=9, vc=vc, t0=8.0)
check("in on one camera, out on the other: both", a + b, [("Gate", "in"), ("Gate", "out")])
vc = Z.VehicleCounter(site_s=0)
a, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="road", track=5, vc=vc)
b, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="gate", track=9, vc=vc, t0=8.0)
check("site_s = 0: cameras counted apart", a + b, [("Gate", "in"), ("Gate", "in")])
vc = Z.VehicleCounter()                                              # the tracker splits a vehicle: two ids, same spot
a, _ = run(path(0.5, 0.2, 0.5, 0.9, 30), cam="road", track=1273, vc=vc)
b, _ = run(path(0.52, 0.2, 0.52, 0.9, 30), cam="road", track=1278, vc=vc, t0=0.05)
check("two track ids on one vehicle (same spot, same time): one in", a + b, [("Gate", "in")])
vc = Z.VehicleCounter()
a, _ = run(path(0.2 + 0.01, 0.2, 0.21, 0.9, 30), zone={**ZONE, "counts": [{**H, "points": [[0.05, 0.5], [0.95, 0.5]]}]}, cam="road", track=1, vc=vc)
b, _ = run(path(0.8, 0.2, 0.8, 0.9, 30), zone={**ZONE, "counts": [{**H, "points": [[0.05, 0.5], [0.95, 0.5]]}]}, cam="road", track=2, vc=vc, t0=0.05)
check("two vehicles side by side, far apart: two in", a + b, [("Gate", "in"), ("Gate", "in")])
ZI = {**ZONE, "regions": [{"name": "Skip", "kind": "ignore", "points": [[0.4, 0.0], [0.6, 0.0], [0.6, 1.0], [0.4, 1.0]]}]}
check("crossing inside a no-detection region: nothing", run(path(0.5, 0.2, 0.5, 0.9, 30), zone=ZI)[0], [])
check("crossing beside the no-detection region: counted", run(path(0.7, 0.2, 0.7, 0.9, 30), zone=ZI)[0], [("Gate", "in")])
ZP = {**ZONE, "counts": [{"name": "Bend", "points": [[0.1, 0.5], [0.5, 0.6], [0.9, 0.5]], "in": [0.5, 0.9]}]}
check("polyline (bent) line", run(path(0.3, 0.2, 0.3, 0.9, 30), zone=ZP)[0], [("Bend", "in")])

# ── slow / fast / low frame rates ────────────────────────────────────────────
check("slow car: 3 s, 0.5 s between looks", run(path(0.5, 0.3, 0.5, 0.75, 8), dt=0.5)[0], [("Gate", "in")])
check("fast bike: 7 looks over the whole picture", run(path(0.5, 0.05, 0.5, 0.95, 7))[0], [("Gate", "in")])

# ── memory ───────────────────────────────────────────────────────────────────
vc = Z.VehicleCounter()
for tr in range(500):
    vc.update("c", tr, (0.5, 0.3), ZONE, 0.0)
vc.prune(100.0)
check("prune drops old tracks", len(vc.t), 0)

# ── noisy detections: 1000 random crossings ──────────────────────────────────
random.seed(7)
ok = wrong = missed = 0
for trial in range(1000):
    down = random.random() < 0.5
    x = random.uniform(0.25, 0.75)
    n = random.randint(12, 60)
    pts = path(x, 0.15, x + random.uniform(-0.1, 0.1), 0.9, n) if down else path(x, 0.9, x + random.uniform(-0.1, 0.1), 0.15, n)
    noisy = [(px + random.gauss(0, 0.004), py + random.gauss(0, 0.006)) for px, py in pts if random.random() > 0.15]  # 15 % lost
    got, _ = run(noisy, track=trial)
    want = [("Gate", "in" if down else "out")]
    ok += got == want
    wrong += bool(got) and got != want
    missed += not got
print(f"      1000 noisy crossings: {ok} right, {missed} missed, {wrong} wrong")
check("noisy crossings: ≥ 99 % right, none wrong", (ok >= 990, wrong), (True, 0))
random.seed(8)
fp = 0
for trial in range(1000):                                   # parked / waiting near the line with noise: never a count
    y = random.choice([0.44, 0.47, 0.53, 0.56])
    noisy = [(0.5 + random.gauss(0, 0.004), y + random.gauss(0, 0.008)) for _ in range(100)]
    fp += bool(run(noisy, track=trial)[0])
check("1000 vehicles waiting next to the line (noisy): no count", fp, 0)

# ── the zone file: counting lines checked on save ────────────────────────────
good = Z.clean({"line": [], "regions": [], "counts": [H, V]})
check("clean keeps valid counting lines", [c["name"] for c in good["counts"]], ["Gate", "Side"])
check("clean: no counts key → empty list", Z.clean({"line": [], "regions": []})["counts"], [])
for why, bad in (("too short", {"counts": [{"name": "A", "points": [[0.5, 0.5], [0.51, 0.5]], "in": [0.5, 0.9]}]}),
                 ("no In side", {"counts": [{"name": "A", "points": [[0.2, 0.5], [0.8, 0.5]]}]}),
                 ("In on the line", {"counts": [{"name": "A", "points": [[0.2, 0.5], [0.8, 0.5]], "in": [0.5, 0.5]}]}),
                 ("one point", {"counts": [{"name": "A", "points": [[0.2, 0.5]], "in": [0.5, 0.9]}]}),
                 ("same name twice", {"counts": [H, {**V, "name": "gate"}]}),
                 ("bad name", {"counts": [{**H, "name": "<b>"}]}),
                 ("5 lines", {"counts": [{**H, "name": f"L{i}"} for i in range(5)]}),
                 ("point outside the frame", {"counts": [{**H, "points": [[0.2, 0.5], [1.2, 0.5]]}]})):
    try:
        Z.clean({"line": [], "regions": [], **bad})
        check(f"clean refuses: {why}", "accepted", "refused")
    except ValueError:
        check(f"clean refuses: {why}", "refused", "refused")
kept = Z.keep_team_regions({"line": [], "regions": [], "counts": []}, {"regions": [], "counts": [H]})
check("the client's editor cannot remove counting lines", kept["counts"], [H])
kept = Z.keep_team_regions({"line": [], "regions": [], "counts": [V]}, {"regions": [], "counts": []})
check("the client's editor cannot add counting lines", kept["counts"], [])

# ── long container truck: cab + container are two boxes (8 Dec 2026) ─────────
# boxes (x1, y1, x2, y2) as counted at the site 7-8 Dec: a cab is narrow and tall at the picture's bottom, the
# container behind it is wide / tall; the counting line here is the horizontal "Gate" (In = downwards)
CAB, BODY = (0.34, 0.43, 0.69, 1.0), (0.07, 0.13, 0.97, 0.99)
CAR, TANKER, BIKE = (0.16, 0.67, 0.63, 1.0), (0.0, 0.38, 0.95, 1.0), (0.45, 0.58, 0.55, 0.71)


def runb(vc, track, t0, box, way="in", n=20, cam="c"):
    pts = path(0.5, 0.2, 0.5, 0.9, n) if way == "in" else path(0.5, 0.9, 0.5, 0.2, n)
    return [c for i, p in enumerate(pts) for c in vc.update(cam, track, p, ZONE, t0 + i * 0.1, box=box)]


vc = Z.VehicleCounter()
got = runb(vc, 1, 0, CAB) + runb(vc, 2, 4, BODY)
check("cab, container 4 s later: one count", got, [("Gate", "in")])
check("… the container is logged as skipped", "container" in (vc.skipped[-1][4] if vc.skipped else ""), True)
vc = Z.VehicleCounter()
check("cab, container 14 s later: one count", runb(vc, 1, 0, CAB) + runb(vc, 2, 14, BODY), [("Gate", "in")])
vc = Z.VehicleCounter()
got = runb(vc, 1, 0, CAB, "out") + runb(vc, 2, 5, BODY, "out") + runb(vc, 3, 9, BODY, "out")
check("cab, container split in two boxes (out): one count", got, [("Gate", "out")])
vc = Z.VehicleCounter()
check("cab, then a body 20 s later: two vehicles", runb(vc, 1, 0, CAB) + runb(vc, 2, 20, BODY), [("Gate", "in")] * 2)
vc = Z.VehicleCounter()
check("cab in, body out 4 s later: two counts", runb(vc, 1, 0, CAB) + runb(vc, 2, 4, BODY, "out"),
      [("Gate", "in"), ("Gate", "out")])
vc = Z.VehicleCounter()
check("car, then a container 5 s later: two counts", runb(vc, 1, 0, CAR) + runb(vc, 2, 5, BODY), [("Gate", "in")] * 2)
vc = Z.VehicleCounter()
check("tanker, tanker 10 s later: two counts", runb(vc, 1, 0, TANKER) + runb(vc, 2, 10, TANKER), [("Gate", "in")] * 2)
vc = Z.VehicleCounter()
check("bus convoy (wide boxes) 8 s apart: two counts", runb(vc, 1, 0, TANKER) + runb(vc, 2, 8, BODY), [("Gate", "in")] * 2)
vc = Z.VehicleCounter()
check("cab, bike 5 s later: two counts", runb(vc, 1, 0, CAB) + runb(vc, 2, 5, BIKE), [("Gate", "in")] * 2)
vc = Z.VehicleCounter()                                   # site 8 Dec 17:23: white car out, dark SUV 9 s later
check("car, low wide SUV 9 s later: two counts", runb(vc, 1, 0, (0.45, 0.63, 0.81, 0.99), way="out") +
      runb(vc, 2, 9, (0.41, 0.75, 0.95, 1.0), way="out"), [("Gate", "out")] * 2)
vc = Z.VehicleCounter()
check("container alone (its cab not counted): counted", runb(vc, 2, 0, BODY), [("Gate", "in")])
vc = Z.VehicleCounter()
check("cab, container on ANOTHER camera: not this rule", runb(vc, 1, 0, CAB, cam="a") + runb(vc, 2, 4, BODY, cam="b"),
      [("Gate", "in")])                                   # (site_s: the other camera's same vehicle — as before)
vc = Z.VehicleCounter(site_s=0)
check("… cameras counted apart: two", runb(vc, 1, 0, CAB, cam="a") + runb(vc, 2, 4, BODY, cam="b"), [("Gate", "in")] * 2)
vc = Z.VehicleCounter()
check("no boxes given: as before (two)", run(path(0.5, 0.2, 0.5, 0.9, 20), vc=vc, track=1)[0] +
      run(path(0.5, 0.2, 0.5, 0.9, 20), vc=vc, track=2, t0=4)[0], [("Gate", "in")] * 2)

# ── vehicles are never perimeter objects ─────────────────────────────────────
PZ = Z.clean({"line": [[0, 0.5], [1, 0.5]], "outside": [0.5, 0.2],
              "regions": [{"name": "Outside", "kind": "near", "points": [[0, 0.2], [1, 0.2], [1, 0.45], [0, 0.45]]},
                          {"name": "Gate watch", "kind": "watch", "points": [[0.8, 0.6], [1, 0.6], [1, 1], [0.8, 1]]}]})
box = lambda cx, fy: (cx - 20, fy - 100, 40, 100)
check("car outside the wall: not reported", Z.describe("car", box(500, 300), PZ, 1000, 1000), None)
check("vehicle in the outside region: not reported", Z.describe("vehicle", box(500, 400), PZ, 1000, 1000), None)
check("vehicle on the perimeter line: not a breach", Z.describe("vehicle", box(500, 520), PZ, 1000, 1000), None)
check("vehicle in a watch region: reported (custom rules)", (Z.describe("vehicle", box(900, 800), PZ, 1000, 1000) or {}).get("regions"), ["Gate watch"])
check("person outside: unchanged", Z.classify("person", box(500, 300), PZ, 1000, 1000), Z.OUTSIDE_PERSON)
check("bag outside: unchanged", Z.classify("backpack", box(500, 300), PZ, 1000, 1000), Z.OUTSIDE_OBJECT)
check("is_vehicle", [Z.is_vehicle(x) for x in ("vehicle", "Car", "truck", "person", "backpack")], [True, True, True, False, False])

print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: ' + ', '.join(FAILS)}")
sys.exit(1 if FAILS else 0)
