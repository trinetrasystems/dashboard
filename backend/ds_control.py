"""Trinetra Perimeter — DeepStream control (the DeepStream page, Trinetra team only). Built on the Workplace
Analytics control module (epms_control.py), site-proven: the same probe / snapshot helpers, engine build, clean stop
and auto-restart supervisor.

Files (data folder, kept across upgrades):
  ds/config.json      cameras + pipeline settings (the page)        ds/zones.json   perimeter zones per camera
  ds/engines/         TensorRT engines (built here, per model and camera count — no rebuild after an upgrade)
  ds/models/          your own models: <name>.onnx + <name>.labels.txt (the image brings the stand-in detector)
  ds/frames/          the last frame of each camera (zone drawing while the pipeline is stopped)
  ds/run/             run configs, intent.json (the user wants it running), pid
  logs/pipeline_*.log, logs/engine_build_*.log
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

import config
from pipeline import zones as Z

ROOT = Path(os.environ.get("PERIMETER_ROOT", "/root/PERIMETER"))
DATA = Path(config.DATA_DIR)
DS = DATA / "ds"
RUN = DS / "run"
ENGINES = DS / "engines"
USER_MODELS = DS / "models"
FRAMES = DS / "frames"
LOGS = DATA / "logs"
IMAGE_MODELS = ROOT / "models"
SHM = Path(os.environ.get("PERIMETER_SHM", "/dev/shm"))
STATE = SHM / "perimeter_state.json"
SNAPS = SHM / "perimeter_snap"
CONFIG = DS / "config.json"
ZONES = DS / "zones.json"
INTENT = RUN / "intent.json"
SAMPLING = RUN / "sampling.json"                      # normal-scene frames the running pipeline saves (captures.py writes it)
PIDF = RUN / "pipeline.pid"
NIGHTLY_FILE = RUN / "nightly_restart.json"           # {"day": iso}: the planned night restart of that day is done
APP = Path(__file__).resolve().parent / "pipeline"
PY = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
YOLO_LIB = "/root/DeepStream-Yolo/nvdsinfer_custom_impl_Yolo/libnvdsinfer_custom_impl_Yolo.so"
BUILD_VIDEO = "/opt/nvidia/deepstream/deepstream/samples/streams/sample_1080p_h264.mp4"
SAMPLE_VIDEOS = "/opt/nvidia/deepstream/deepstream/samples/streams"
MUX_W, MUX_H = 1920, 1080                             # the pipeline's frame size: zones, normal frames, the banks
CAM_RE = re.compile(r"^[A-Za-z0-9-]{1,40}$")          # the dashboard's file names: <camera>_<class>_<time>.jpg
MAX_CAMERAS = 16
ENGINE_STEP = 4                                       # engines for 4, 8, 12, 16 cameras: adding one camera rarely rebuilds
SERIALIZE_RE = re.compile(r"serialize cuda engine to file:\s*(\S+)\s+successfully", re.I)
# the build has died even when gst-launch hangs on ("Caught SIGSEGV … Spinning"): stop at once, never "still building"
BUILD_CRASH_RE = re.compile(r"Caught SIGSEGV|Segmentation fault|buildSerializedNetwork: Error Code|Failed to build cuda engine|"
                            r"build engine file failed|Could not find any implementation|FAILED TensorRT\.trtexec|"
                            r"Building engine failed", re.I)
LOWMEM_RE = re.compile(r"Device memory is insufficient", re.I)
# Automatic restart (as Workplace Analytics, 19 Nov 2026): a stop nobody asked for → started again at once; after a
# memory (safety) stop RESTART_SETTLE_S later; still short of RESTART_MIN_GB FREE_MEM_AFTER_S after the stop → memory is
# freed once (a stray pipeline, stale helpers, the page cache); max MAX_RESTARTS_PER_HOUR — after that once every
# RESTART_BACKOFF_S (28 Nov 2026: it used to wait until the hour had passed, so a site stayed blind for up to an hour).
# Only Stop on the page keeps it off.
MAX_RESTARTS_PER_HOUR, RESTART_MIN_GB = 5, 2.0
RESTART_BACKOFF_S = 600
RESTART_SETTLE_S = 30
FREE_MEM_AFTER_S = 60
DEFAULTS = {"streams": [], "model": "", "threshold": 0.40, "save_every_s": 5, "frame_skip": 2, "loop_files": True,
            "nightly_restart": "00:00", "classes": [], "night_saturation_max": 12, "mode_hysteresis_s": 30,
            "detect_every": 1}
# classes: the model's labels the pipeline reports ([] = all; PERIMETER_THROW_DETECTION_SPEC yolo.classes_keep, e.g. person,
# backpack, handbag, suitcase of a COCO model) — the others are dropped inside nvinfer (filter-out-class-ids).
# Per camera "throw": true = throw detection on that camera (spec §7.4): every frame is decoded and looked at (the frame
# skip above does not apply to it) — a thrown object is in the picture for only 5–15 frames. "throw_dir" (28 Nov 2026):
# both (default) / in / out = which way over the line a throw is reported ("thrown in" / "thrown out").
# Landing memory (PatchCore, step E): per camera with a landing zone, built from its Normal frames (Recordings) by the
# "Build landing memory" job (pipeline/bank.py in its own process; the pipeline keeps running) into ds/banks/.
# Day / night (spec §7.3): night when the picture's mean colour saturation (HSV, 0–255) stays under night_saturation_max for
# mode_hysteresis_s (an IR picture is grey), day when above as long.

THROW_DIRS = ("both", "in", "out")
BANKS = DS / "banks"
LANDING = DS / "landing"
LANDING_STATE = SHM / "perimeter_landing_state.json"
router = APIRouter()
_lock = threading.Lock()


def _ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def write_atomic(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _exists(p) -> bool:
    try:
        return Path(p).exists()
    except OSError:                                   # e.g. /root not readable outside the container
        return False


def available() -> bool:
    """DeepStream is here (the Jetson container): pyds + the YOLO parser"""
    return _exists(YOLO_LIB) and _exists("/opt/nvidia/deepstream/deepstream")


# ════════════════════════════════════════════════════════════════════════════
# models
# ════════════════════════════════════════════════════════════════════════════
def list_models() -> list:
    """every <name>.onnx with its <name>.labels.txt: the image's stand-in detector + the site's own (ds/models)"""
    out = []
    for d, kind in ((USER_MODELS, "site"), (IMAGE_MODELS, "built-in")):
        try:
            files = sorted(d.glob("*.onnx")) if d.is_dir() else []
        except OSError:
            files = []
        for f in files:
            lab = f.with_name(f.stem + ".labels.txt")
            labels = [x.strip() for x in lab.read_text().splitlines() if x.strip()] if lab.is_file() else []
            if labels:
                out.append({"name": f.name, "path": str(f), "labels": labels, "kind": kind,
                            "engines": engines_of(f.stem)})
    return out


def model_by_name(name: str) -> Optional[dict]:
    ms = list_models()
    return next((m for m in ms if m["name"] == name), None) or (ms[0] if ms and not name else None)


def engines_of(stem: str) -> list:
    rx = re.compile(re.escape(stem) + r"_b(\d+)_gpu0_fp16\.engine$")
    return sorted(int(m.group(1)) for e in ENGINES.glob(f"{stem}_b*_gpu0_fp16.engine") if (m := rx.match(e.name))) if ENGINES.is_dir() else []


def engine_plan(model: dict, n: int) -> dict:
    """the smallest built engine for >= n cameras, else the size to build (a multiple of 4)"""
    need = max(1, n)
    have = [b for b in model["engines"] if b >= need]
    size = min(have) if have else ((need + ENGINE_STEP - 1) // ENGINE_STEP) * ENGINE_STEP
    stem = Path(model["name"]).stem
    return {"size": size, "file": str(ENGINES / f"{stem}_b{size}_gpu0_fp16.engine"), "built": bool(have),
            "minutes": round(6 + size)}


PGIE_T = """[property]
gpu-id=0
net-scale-factor=0.0039215697906911373
model-color-format=0
onnx-file={onnx}
model-engine-file={engine}
labelfile-path={labels}
batch-size={batch}
network-mode=2
num-detected-classes={nc}
interval={interval}
gie-unique-id=1
process-mode=1
network-type=0
cluster-mode=2
workspace-size={ws}
infer-dims=3;{h};{w}
maintain-aspect-ratio=1
symmetric-padding=1
parse-bbox-func-name=NvDsInferParseYoloCuda
custom-lib-path={lib}
engine-create-func-name=NvDsInferYoloCudaEngineGet
{filt}
[class-attrs-all]
nms-iou-threshold=0.45
pre-cluster-threshold={th}
topk=100
"""


_DIMS: dict = {}
# TensorRT's working memory for trying layer options while it builds an engine. Without it nvinfer gives the builder
# its default (~450 MB): enough for a 640 model, not for a 960 one at batch 4 ("Device memory is insufficient" →
# "Error Code 10: Could not find any implementation" → SIGSEGV, 5 Dec 2026). Used only at the build; a built engine
# keeps the memory its chosen layers need.
BUILD_WORKSPACE_MB = 2048


def input_hw(onnx_path: str) -> tuple:
    """the model's input height, width from its ONNX (a site model may be trained at 960, not 640); 640x640 when it
    cannot be read. Read once per file version (only at an engine build / pipeline start)"""
    try:
        key = (onnx_path, os.stat(onnx_path).st_mtime_ns)
        if key not in _DIMS:
            import onnx
            dims = onnx.load(onnx_path, load_external_data=False).graph.input[0].type.tensor_type.shape.dim
            h, w = dims[2].dim_value, dims[3].dim_value
            _DIMS[key] = (h, w) if 160 <= h <= 2048 and 160 <= w <= 2048 else (640, 640)
        return _DIMS[key]
    except Exception:
        return 640, 640


def pgie_text(model: dict, engine: str, batch: int, th: float, keep: Optional[list] = None, every: int = 1) -> str:
    """keep: the labels to report (None / [] = all); the others are dropped by nvinfer itself (filter-out-class-ids) —
    the engine does not change, so no rebuild. every: the detector runs on every Nth frame (nvinfer interval = N-1); the
    NvDCF tracker carries the objects through the frames between, and every frame is still decoded (motion / throw)"""
    lab = Path(model["path"]).with_name(Path(model["path"]).stem + ".labels.txt")
    drop = [str(i) for i, l in enumerate(model["labels"]) if keep and l not in keep]
    h, w = input_hw(model["path"])
    return PGIE_T.format(onnx=model["path"], engine=engine, h=h, w=w, ws=BUILD_WORKSPACE_MB, labels=lab, batch=batch, nc=len(model["labels"]), lib=YOLO_LIB, th=th,
                         interval=max(0, int(every) - 1), filt=f"filter-out-class-ids={';'.join(drop)}\n" if drop else "")


# ════════════════════════════════════════════════════════════════════════════
# config + zones
# ════════════════════════════════════════════════════════════════════════════
def load_config() -> dict:
    return {**DEFAULTS, **(read_json(CONFIG, {}) or {})}


def check_config(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("invalid settings")
    cfg = {**DEFAULTS, **{k: raw[k] for k in DEFAULTS if k in raw}}
    streams, seen = [], set()
    for s in cfg["streams"] or []:
        name, uri = str(s.get("name", "")).strip(), str(s.get("uri", "")).strip()
        if not CAM_RE.match(name):
            raise ValueError(f"camera name “{name}”: 1–40 letters, numbers or dashes (no spaces or underscores)")
        if name.lower() in seen:
            raise ValueError(f"two cameras are named {name}")
        seen.add(name.lower())
        if not re.match(r"^(rtsp|rtsps)://\S+$", uri) and not re.match(r"^file:///\S+$", uri):
            raise ValueError(f"{name}: the stream address starts with rtsp:// (a camera) or file:/// (a video on the Jetson)")
        if uri.startswith("file://") and (".." in uri or not re.search(r"\.(mp4|mkv|avi|mov|h264|h265|264|265|ts|m4v)$", uri, re.I)):
            raise ValueError(f"{name}: a video file (.mp4, .mkv, .avi, .mov, .h264, .h265, .ts)")
        if uri.startswith("file://") and available() and not _exists(uri[7:]):
            raise ValueError(f"{name}: no video file {uri[7:]} on the Jetson")
        tr = s.get("transport", "tcp")
        way = s.get("throw_dir") or "both"
        if way not in THROW_DIRS:
            raise ValueError(f"{name}: throw direction both, in or out")
        streams.append({"name": name, "uri": uri, "transport": "udp" if tr == "udp" else "tcp", "enabled": bool(s.get("enabled", True)),
                        "throw": bool(s.get("throw", False)), "throw_dir": way})
    if len(streams) > MAX_CAMERAS:
        raise ValueError(f"at most {MAX_CAMERAS} cameras on one Jetson")
    cfg["streams"] = streams
    try:
        cfg["threshold"] = round(min(0.95, max(0.05, float(cfg["threshold"]))), 2)
        cfg["save_every_s"] = int(min(300, max(1, int(cfg["save_every_s"]))))
        cfg["frame_skip"] = int(min(10, max(0, int(cfg["frame_skip"]))))
    except (TypeError, ValueError):
        raise ValueError("threshold / image interval / frame skip must be numbers")
    cfg["loop_files"] = bool(cfg["loop_files"])
    try:
        cfg["night_saturation_max"] = int(min(80, max(1, int(cfg["night_saturation_max"]))))
        cfg["mode_hysteresis_s"] = int(min(600, max(5, int(cfg["mode_hysteresis_s"]))))
        cfg["detect_every"] = int(min(4, max(1, int(cfg.get("detect_every") or 1))))
    except (TypeError, ValueError):
        raise ValueError("day / night: numbers")
    classes = cfg.get("classes") or []
    if not isinstance(classes, list) or len(classes) > 200:
        raise ValueError("classes: a list of the model's labels")
    cfg["classes"] = list(dict.fromkeys(str(c).strip() for c in classes if str(c).strip()))
    nr = str(cfg.get("nightly_restart") or "").strip()
    if nr and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", nr):
        raise ValueError("nightly restart: a time HH:MM (empty = off)")
    cfg["nightly_restart"] = nr
    if cfg["model"] and not model_by_name(cfg["model"]):
        raise ValueError(f"model {cfg['model']} not found")
    m = model_by_name(cfg["model"])
    if m and cfg["classes"]:
        bad = [c for c in cfg["classes"] if c not in m["labels"]]
        if bad:
            raise ValueError(f"not a class of {m['name']}: {', '.join(bad)[:120]}")
        if set(cfg["classes"]) == set(m["labels"]):
            cfg["classes"] = []                       # every class = no filter
    return cfg


def load_zones() -> dict:
    return read_json(ZONES, {}) or {}


# ════════════════════════════════════════════════════════════════════════════
# probe + snapshot (the Workplace Analytics helpers: a separate process, never inside the dashboard)
# ════════════════════════════════════════════════════════════════════════════
PROBE_GI = r"""
import json, sys, time
import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst
Gst.init(None)
uri, timeout, transport = sys.argv[1], float(sys.argv[2]), sys.argv[3]
r = {"ok": False, "error": "no video within %d s" % timeout}
pipe = Gst.Pipeline()
src, sink = Gst.ElementFactory.make("uridecodebin"), Gst.ElementFactory.make("fakesink")
src.set_property("uri", uri)
src.set_property("caps", Gst.Caps.from_string("video/x-h264, parsed=true; video/x-h265, parsed=true; image/jpeg, parsed=true; video/x-raw; video/x-raw(ANY)"))
sink.set_property("sync", False)
pipe.add(src); pipe.add(sink)
def setup(_o, s):
    if s.find_property("protocols"): s.set_property("protocols", 7 if transport == "udp" else 4)
    if s.find_property("latency"): s.set_property("latency", 200)
src.connect("source-setup", setup)
def pad_added(_e, pad):
    c = pad.get_current_caps() or pad.query_caps(None)
    if c.to_string().startswith(("video/", "image/")) and not sink.get_static_pad("sink").is_linked():
        pad.link(sink.get_static_pad("sink"))
src.connect("pad-added", pad_added)
seen = {}
def on_buf(pad, info):
    if "caps" not in seen:
        c = pad.get_current_caps()
        if c: seen["caps"] = c.get_structure(0)
    return Gst.PadProbeReturn.OK
sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, on_buf)
pipe.set_state(Gst.State.PLAYING)
bus, end = pipe.get_bus(), time.time() + timeout
while time.time() < end and "caps" not in seen:
    m = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
    if m:
        if m.type == Gst.MessageType.ERROR:
            e, dbg = m.parse_error()
            r["error"] = e.message + (" — " + dbg.splitlines()[-1][-200:] if dbg else "")   # the debug line says 401 / 404 / timeout
        break
pipe.set_state(Gst.State.NULL)
if "caps" in seen:
    st = seen["caps"]; name = st.get_name()
    okw, w = st.get_int("width"); okh, h = st.get_int("height")
    r = {"ok": True, "width": w if okw else 0, "height": h if okh else 0,
         "codec": {"video/x-h264": "H.264", "video/x-h265": "H.265", "image/jpeg": "MJPEG"}.get(name, name.split("/")[-1])}
    okf, n, d = st.get_fraction("framerate")
    if okf and n > 0 and d > 0: r["fps"] = round(n / d, 2)
print(json.dumps(r))
"""

SNAP_GI = r"""
import json, os, sys, time
import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst
import numpy as np, cv2
Gst.init(None)
uri, transport, out, timeout = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
skip = 3 if uri.startswith("rtsp") else 12
pipe = Gst.Pipeline()
mk = Gst.ElementFactory.make
src, conv, caps, sink = mk("uridecodebin"), mk("nvvideoconvert"), mk("capsfilter"), mk("appsink")
src.set_property("uri", uri)
caps.set_property("caps", Gst.Caps.from_string("video/x-raw, format=BGRx"))
sink.set_property("sync", False); sink.set_property("max-buffers", 2); sink.set_property("drop", True)
for e in (src, conv, caps, sink): pipe.add(e)
conv.link(caps); caps.link(sink)
def setup(_o, s):
    if s.find_property("protocols"): s.set_property("protocols", 7 if transport == "udp" else 4)
    if s.find_property("latency"): s.set_property("latency", 300)
src.connect("source-setup", setup)
def pad_added(_e, pad):
    c = pad.get_current_caps() or pad.query_caps(None)
    if c.to_string().startswith("video/") and not conv.get_static_pad("sink").is_linked(): pad.link(conv.get_static_pad("sink"))
src.connect("pad-added", pad_added)
pipe.set_state(Gst.State.PLAYING)
r, n, end, bus = {"ok": False, "error": "no frame within %d s" % timeout}, 0, time.time() + timeout, pipe.get_bus()
while time.time() < end:
    m = bus.pop_filtered(Gst.MessageType.ERROR)
    if m:
        e, dbg = m.parse_error(); r["error"] = e.message + (" — " + dbg.splitlines()[-1][-200:] if dbg else ""); break
    smp = sink.emit("try-pull-sample", 500 * Gst.MSECOND)
    if smp is None: continue
    n += 1
    if n < skip: continue
    st = smp.get_caps().get_structure(0); w, h = st.get_value("width"), st.get_value("height")
    buf = smp.get_buffer(); ok, mi = buf.map(Gst.MapFlags.READ)
    a = np.frombuffer(mi.data, np.uint8); stride = len(a) // h
    img = a[: stride * h].reshape(h, stride)[:, : w * 4].reshape(h, w, 4)[:, :, :3].copy()
    buf.unmap(mi)
    img = cv2.resize(img, (960, int(960 * h / w)), interpolation=cv2.INTER_AREA)
    tmp = out + ".tmp.jpg"; cv2.imwrite(tmp, img, [cv2.IMWRITE_JPEG_QUALITY, 88]); os.replace(tmp, out)
    r = {"ok": True, "width": w, "height": h}; break
pipe.set_state(Gst.State.NULL)
print(json.dumps(r))
"""
_SNAP_SEM = threading.BoundedSemaphore(2)


def _helper(script: str, args: list, timeout: float) -> dict:
    if not available():
        return {"ok": False, "error": "DeepStream is not installed here (only on the Jetson)"}
    try:
        p = subprocess.run([PY, "-c", script, *args], capture_output=True, text=True, timeout=timeout)
        lines = [l for l in p.stdout.splitlines() if l.startswith("{")]
        return json.loads(lines[-1]) if lines else {"ok": False, "error": (p.stderr.strip().splitlines() or ["no answer"])[-1][:200]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"no answer within {timeout:.0f} s"}


def probe(uri: str, transport: str) -> dict:
    with _SNAP_SEM:
        return _helper(PROBE_GI, [uri, "10", transport], 25)


def grab_frame(cam: dict) -> dict:
    FRAMES.mkdir(parents=True, exist_ok=True)
    with _SNAP_SEM:
        return _helper(SNAP_GI, [cam["uri"], cam.get("transport", "tcp"), str(FRAMES / f"{cam['name']}.jpg"), "12"], 30)


# ════════════════════════════════════════════════════════════════════════════
# the pipeline process
# ════════════════════════════════════════════════════════════════════════════
PROC = None
RESTARTS: list = []
DOWN = {"since": None, "said": 0.0, "freed": False}


def intent() -> bool:
    return bool((read_json(INTENT, {}) or {}).get("running"))


def set_intent(v: bool, by: str = ""):
    write_atomic(INTENT, json.dumps({"running": bool(v), "at": datetime.now().isoformat(timespec="seconds"), "by": by}))


def pid_alive() -> Optional[int]:
    global PROC
    if PROC is not None and PROC.poll() is not None:
        PROC = None                                   # reaped: never a zombie
    try:
        pid = int(PIDF.read_text())
        os.kill(pid, 0)
        return pid if Path(f"/proc/{pid}/cmdline").read_bytes().find(b"perimeter_pipeline.py") >= 0 else None
    except Exception:
        return None


def host_health() -> dict:
    mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo") if ":" in l}
    temps = []
    for p in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
        try:
            temps.append(int(p.read_text()) / 1000)
        except Exception:                             # some Jetson zones cannot be read (as Workplace Analytics)
            pass
    du = shutil.disk_usage(DATA)
    return {"mem_available_gb": round(mem.get("MemAvailable", 0) / 1048576, 2), "mem_total_gb": round(mem.get("MemTotal", 0) / 1048576, 1),
            "temp_c": round(max(temps)) if temps else None, "free_disk_gb": round(du.free / 1e9, 1)}


def pipeline_logs() -> list:
    return sorted(LOGS.glob("pipeline_*.log"))


def read_tail(path: Path, n: int) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - n))
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def launch():
    global PROC
    LOGS.mkdir(parents=True, exist_ok=True)
    for old in pipeline_logs()[:-9]:
        old.unlink()                                  # the last 10 run logs
    lf = LOGS / f"pipeline_{_ts()}.log"
    with open(lf, "a") as f:
        PROC = subprocess.Popen([PY, "-u", str(APP / "perimeter_pipeline.py"), "--config", str(RUN / "config_run.json"),
                                 "--pgie", str(RUN / "pgie_run.txt")], stdout=f, stderr=subprocess.STDOUT,
                                cwd=str(APP), start_new_session=True, env={**os.environ, "TRINETRA_DATA": str(DATA)})
    PIDF.write_text(str(PROC.pid))
    return PROC, lf


def stop_pipeline(say=print):
    pid = pid_alive()
    if not pid:
        say("pipeline not running")
        return
    say(f"stopping the pipeline (pid {pid}): clean stop, up to 30 s")
    os.kill(pid, signal.SIGTERM)
    for _ in range(60):
        time.sleep(0.5)
        if not pid_alive():
            say("pipeline stopped cleanly")
            return
    os.kill(pid, signal.SIGKILL)
    time.sleep(1)
    say("pipeline did not stop in 30 s - killed")


def exit_reason() -> Optional[str]:
    if pid_alive():
        return None
    st = read_json(STATE, {}) or {}
    return (st.get("exit_reason") or ("crash" if st.get("running") else None)) if st else None


def running_state() -> dict:
    st = read_json(STATE, {}) or {}
    pid = pid_alive()
    return st if pid and st.get("running") and st.get("pid") == pid else {}


# ─── jobs (start / build engine / stop): one at a time, step by step, shown on the page ───────────────────────────
class Job:
    def __init__(self, action: str):
        self.action, self.status, self.lines, self.error = action, "running", [], None
        self.started, self.ended, self.cancel = datetime.now().isoformat(timespec="seconds"), None, False

    def log(self, msg: str):
        line = f"{datetime.now():%H:%M:%S} {msg}"
        self.lines.append(line)
        del self.lines[:-400]
        print(f"[ds] {msg}", flush=True)

    def summary(self) -> dict:
        return {"action": self.action, "status": self.status, "started": self.started, "ended": self.ended,
                "error": self.error, "lines": self.lines[-120:]}


JOB: Optional[Job] = None


def start_job(action: str, fn) -> Job:
    global JOB
    with _lock:
        if JOB and JOB.status == "running":
            raise HTTPException(409, f"Busy: {JOB.action} is still running")
        JOB = job = Job(action)

    def run():
        try:
            fn(job)
            job.status = "done"
        except Exception as e:
            job.status, job.error = "failed", str(e)
            job.log(f"FAILED: {e}")
        job.ended = datetime.now().isoformat(timespec="seconds")
    threading.Thread(target=run, daemon=True, name=f"ds-{action}").start()
    return job


def mem_free_gb() -> float:
    mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo") if ":" in l}
    return round(mem.get("MemFree", 0) / 1048576, 2)


def free_file_cache(job: Job):
    """On a Jetson the CPU and GPU share the RAM and TensorRT counts the Linux file cache as used: with GBs of cache it
    sees ~0.3 GB free, skips every tactic and fails (5 Dec 2026, a 960 model). The host unit perimeter-dropcache.path
    (host/memory) frees the cache when this request file appears; without it (a laptop, an older install) the build
    goes on as before."""
    req, done = RUN / "drop_caches.request", RUN / "drop_caches.done"
    before = mem_free_gb()
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        t = time.time()
        req.write_text(f"{t:.0f}\n")
        for _ in range(60):                           # up to 30 s (a sync can take a moment)
            time.sleep(0.5)
            if not req.exists() and done.is_file() and done.stat().st_mtime >= t - 1:
                time.sleep(0.5)
                job.log(f"file cache freed: {before} → {mem_free_gb()} GB free memory for TensorRT")
                return
        req.unlink(missing_ok=True)
        job.log(f"NOTE: the host did not free the file cache (perimeter-dropcache not installed) — {before} GB free memory")
    except OSError as e:
        job.log(f"NOTE: could not ask the host to free the file cache ({e})")


class LowMemory(RuntimeError):
    """the build died for lack of TensorRT working memory (a smaller batch may still build)"""


def input_name(onnx_path: str) -> str:
    try:
        import onnx
        return onnx.load(onnx_path, load_external_data=False).graph.input[0].name or "input"
    except Exception:
        return "input"


def build_engine(job: Job, model: dict, plan: dict, cameras: Optional[int] = None) -> dict:
    """Builds the FP16 TensorRT engine; returns the plan actually built.
    5 Dec 2026 (J-Hyderabad, L4T R36.4.2): TensorRT there gets only ~10-220 MB of working memory while it tries layer
    options (EPMS on R36.4.7: plenty) - a 640 model still builds, a 960 model for 4 cameras does not (layer 2 needs
    >= 98 MB: "Error Code 10: Could not find any implementation" → SIGSEGV). So: (1) trtexec with an explicit 2 GB
    workspace (the DeepStream-Yolo library never sets one on TensorRT 10; nvinfer's workspace-size does not reach it),
    (2) the file cache freed + memory compacted first (host perimeter-dropcache), (3) when the engine for N (a multiple
    of 4) cameras dies for lack of memory, the engine for the exact camera count is built instead (half the memory for
    2 cameras); a larger engine is tried again only when cameras are added."""
    h = host_health()
    if h["mem_available_gb"] < 2.5:
        raise RuntimeError(f"only {h['mem_available_gb']} GB RAM available (< 2.5 GB) - not building")
    free_file_cache(job)
    try:
        _build_one(job, model, plan)
        return plan
    except LowMemory as e:
        n = max(1, int(cameras or plan["size"]))
        if n >= plan["size"]:
            raise RuntimeError(f"{e} — this Jetson has too little TensorRT memory for this model even for {n} camera(s): "
                               f"use a 640 model or update the Jetson's system (L4T)") from None
        stem = Path(model["name"]).stem
        small = {**plan, "size": n, "file": str(ENGINES / f"{stem}_b{n}_gpu0_fp16.engine"), "minutes": round(6 + n)}
        job.log(f"too little TensorRT memory on this Jetson for a {plan['size']}-camera engine of {model['name']} — "
                f"building it for the {n} camera(s) in use instead")
        free_file_cache(job)
        try:
            _build_one(job, model, small)
        except LowMemory as e2:
            raise RuntimeError(f"{e2} — even for {n} camera(s): use a 640 model or update the Jetson's system (L4T)") from None
        return small


def _build_argv(model: dict, size: int, target_tmp: Path, work: Path) -> tuple:
    """trtexec (explicit workspace) when the image has it, else the Workplace Analytics way (gst-launch + nvinfer)"""
    trt = shutil.which("trtexec") or ("/usr/src/tensorrt/bin/trtexec" if Path("/usr/src/tensorrt/bin/trtexec").is_file() else None)
    if trt:
        h, w = input_hw(model["path"])
        name = input_name(model["path"])
        return "trtexec", [trt, f"--onnx={model['path']}", "--fp16", f"--minShapes={name}:1x3x{h}x{w}",
                           f"--optShapes={name}:{size}x3x{h}x{w}", f"--maxShapes={name}:{size}x3x{h}x{w}",
                           f"--memPoolSize=workspace:{BUILD_WORKSPACE_MB}M", "--skipInference", f"--saveEngine={target_tmp}"]
    (work / "build_infer.txt").write_text(pgie_text(model, str(target_tmp.with_suffix("")), size, 0.4))
    return "nvinfer", ["gst-launch-1.0", "-e", "uridecodebin", f"uri=file://{BUILD_VIDEO}", "!", "m.sink_0", "nvstreammux",
                       "name=m", "batch-size=1", "width=1920", "height=1080", "!", "nvinfer",
                       f"config-file-path={work / 'build_infer.txt'}", f"batch-size={size}", "!", "fakesink", "sync=false"]


def _build_one(job: Job, model: dict, plan: dict):
    ENGINES.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    work = ENGINES / "build_tmp"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    target = Path(plan["file"])
    tmp = target.with_name(target.name + ".tmp")
    tmp.unlink(missing_ok=True)
    how, argv = _build_argv(model, plan["size"], tmp, work)
    h, w = input_hw(model["path"])
    minutes = round(plan["minutes"] * max(1.0, h * w / (640 * 640)))    # a 960 model: ~2.25x (b2 at 960 on R36.4.2: see the log)
    limit_s = max(minutes * 2.5, 30) * 60
    log_path = LOGS / f"engine_build_b{plan['size']}_{_ts()}.log"
    for old in sorted(LOGS.glob("engine_build_*.log"))[:-5]:
        old.unlink()
    job.log(f"building the FP16 TensorRT engine of {model['name']} for {plan['size']} cameras with {how} "
            f"(one-time, ~{minutes} min)")
    t0, pos, note, done, lowmem, passed = time.time(), 0, time.time(), None, 0, False
    with open(log_path, "w") as f:
        f.write("$ " + " ".join(argv) + "\n")
        f.flush()
        p = subprocess.Popen(argv, cwd=work, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        while True:
            with open(log_path, errors="ignore") as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
            for line in chunk.splitlines():
                m = SERIALIZE_RE.search(line)
                if m:
                    done = Path(m.group(1)) if Path(m.group(1)).is_absolute() else work / m.group(1)
                if "PASSED TensorRT.trtexec" in line:
                    passed = True
                if LOWMEM_RE.search(line):
                    lowmem += 1
                if BUILD_CRASH_RE.search(line) and not done and not passed:
                    msg = f"the engine build failed: {line.strip()[-160:]} — see {log_path.name}"
                    raise (LowMemory if lowmem else RuntimeError)(msg)
            if how == "trtexec" and p.poll() is not None:
                if p.returncode == 0 and passed and tmp.is_file() and tmp.stat().st_size > 0:
                    done = tmp
                    break
                raise (LowMemory if lowmem else RuntimeError)(
                    f"the engine build stopped (exit code {p.returncode}) before the engine was saved — see {log_path.name}")
            if how == "nvinfer" and done and done.is_file():
                break
            if job.cancel:
                raise RuntimeError("stopped by the user during the engine build")
            if how == "nvinfer" and p.poll() is not None and not done:
                raise (LowMemory if lowmem else RuntimeError)(
                    f"the engine build stopped (exit code {p.returncode}) before the engine was saved — see {log_path.name}")
            if time.time() - t0 > limit_s:
                raise RuntimeError(f"the engine build took too long (over {limit_s / 60:.0f} min)")
            if time.time() - note > 60:
                note = time.time()
                job.log(f"... still building ({(time.time() - t0) / 60:.0f} of ~{minutes} min)")
            time.sleep(1)
    finally:
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGINT)
                time.sleep(3)
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            p.wait()
        if not done:
            tmp.unlink(missing_ok=True)
    if done != tmp:
        shutil.move(str(done), str(tmp))
    os.sync()
    os.replace(tmp, target)
    shutil.rmtree(work, ignore_errors=True)
    job.log(f"engine built in {(time.time() - t0) / 60:.1f} min → {target.name}")


def run_plan(cfg: dict):
    streams = [s for s in cfg["streams"] if s["enabled"]]
    if not streams:
        raise RuntimeError("no camera switched on: add one on the Cameras tab")
    model = model_by_name(cfg["model"])
    if not model:
        raise RuntimeError("no model: put <name>.onnx + <name>.labels.txt in the data folder's ds/models")
    return streams, model, engine_plan(model, len(streams))


def write_run_configs(cfg: dict, streams: list, model: dict, plan: dict):
    run = {"streams": [{"name": s["name"], "type": "file" if s["uri"].startswith("file://") else "rtsp", "uri": s["uri"],
                        "transport": s["transport"], "throw": bool(s.get("throw")), "throw_dir": s.get("throw_dir") or "both"}
                       for s in streams],
           "labels": model["labels"], "classes": cfg.get("classes") or [], "save_every_s": cfg["save_every_s"],
           "frame_skip": cfg["frame_skip"], "loop_files": cfg["loop_files"], "incoming": config.INCOMING_DIR,
           "zones_file": str(ZONES), "sampling_file": str(SAMPLING), "throws_dir": str(DS / "throws"),
           "banks_dir": str(BANKS), "landing_dir": str(LANDING), "feedback_file": str(DATA / "feedback" / "feedback.jsonl"),
           "keep_days": config.IMAGE_RETENTION_DAYS,                     # 0 or less: kept forever (as the images)
           "mode": {"night_saturation_max": cfg["night_saturation_max"], "hysteresis_s": cfg["mode_hysteresis_s"]}}
    write_atomic(RUN / "config_run.json", json.dumps(run, indent=1))
    write_atomic(RUN / "pgie_run.txt", pgie_text(model, plan["file"], len(streams), cfg["threshold"], reported_classes(cfg, model),
                                                       cfg.get("detect_every", 1)))


def reported_classes(cfg: dict, model: dict) -> list:
    """the classes nvinfer keeps: the chosen ones + always the model's vehicle classes (4 Dec 2026: the Vehicles tab counts
    them on the counting lines; they are never perimeter objects — zones.describe); [] = every class"""
    keep = list(cfg.get("classes") or [])
    if not keep:
        return []
    return keep + [l for l in model["labels"] if Z.is_vehicle(l) and l not in keep]


def wait_ready(job: Job, n: int):
    t0 = time.time()
    while time.time() - t0 < 180:
        st = running_state()
        if st and st.get("frames", 0) > 0:
            on = sum(1 for s in st.get("streams", []) if s.get("online"))
            job.log(f"pipeline running: {on} of {n} camera(s) delivering frames")
            return
        if not pid_alive():
            tail = read_tail(pipeline_logs()[-1], 3000).strip().splitlines()[-6:] if pipeline_logs() else []
            raise RuntimeError("the pipeline stopped while starting: " + " | ".join(tail)[-400:])
        time.sleep(2)
    job.log("pipeline started; no frames yet after 3 min (cameras are retried every 10 s)")


def do_start(job: Job):
    cfg = load_config()
    streams, model, plan = run_plan(cfg)
    if pid_alive():
        stop_pipeline(job.log)
    if not Path(plan["file"]).is_file():
        plan = build_engine(job, model, plan, len(streams))
    else:
        job.log(f"engine ready: {Path(plan['file']).name}")
    if job.cancel:
        raise RuntimeError("cancelled")
    write_run_configs(cfg, streams, model, plan)
    h = host_health()
    if h["mem_available_gb"] < 1.5:
        raise RuntimeError(f"only {h['mem_available_gb']} GB RAM available (< 1.5 GB) - not starting")
    _, lf = launch()
    set_intent(True, "started on the DeepStream page")
    job.log(f"pipeline started ({len(streams)} camera(s), model {model['name']}, log {lf.name})")
    wait_ready(job, len(streams))


def do_stop(job: Job):
    set_intent(False, "stopped on the DeepStream page")
    stop_pipeline(job.log)


def do_build(job: Job):
    cfg = load_config()
    streams, model, plan = run_plan(cfg)
    if Path(plan["file"]).is_file():
        job.log(f"engine already built: {Path(plan['file']).name}")
        return
    was = pid_alive()
    if was:
        stop_pipeline(job.log)
    plan = build_engine(job, model, plan, len(streams))
    if was and intent():
        write_run_configs(cfg, streams, model, plan)
        launch()
        job.log("pipeline started again")


# ─── supervisor: the user wants it running but it is not (crash, stall, safety, reboot) → start it again ──────────
def free_memory() -> str:
    """memory held while the pipeline is stopped (as Workplace Analytics): a stray perimeter_pipeline.py the pid file does
    not point to (one that hung while exiting), helper processes of this dashboard (probes / frame grabs) older than
    2 min; then the page cache (best effort). The dashboard and a running pipeline are never touched."""
    done, me, cur = [], os.getpid(), pid_alive()
    try:
        btime = next(int(l.split()[1]) for l in open("/proc/stat") if l.startswith("btime"))
    except (OSError, StopIteration):
        btime = 0
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) in (1, me, cur):
            continue
        try:
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            st = (d / "stat").read_text().rsplit(")", 1)[1].split()          # after "(comm)": state ppid … starttime (#20)
            ppid, age = int(st[1]), time.time() - (btime + int(st[19]) / os.sysconf("SC_CLK_TCK"))
        except (OSError, ValueError, IndexError):
            continue
        if "perimeter_pipeline.py" in cmd or (ppid == me and age > 120 and " -c " in cmd):
            try:
                os.kill(int(d.name), signal.SIGKILL)
                done.append(f"killed pid {d.name} ({cmd[:60].strip()}…)")
            except OSError:
                pass
    try:
        os.sync()
        with open("/proc/sys/vm/drop_caches", "w") as f:
            f.write("1")
        done.append("page cache dropped")
    except OSError:
        pass
    return ", ".join(done) or "nothing to free"


def supervise_once(now: Optional[float] = None):
    now = now or time.time()
    if not intent() or pid_alive() or (JOB and JOB.status == "running"):
        DOWN.update(since=None, freed=False)
        return None
    if not (RUN / "config_run.json").exists():
        return None
    if DOWN["since"] is None:
        DOWN.update(since=now, said=now - 480, freed=False)
    why = exit_reason() or "dashboard restart"
    down = now - DOWN["since"]
    if why == "safety" and down < RESTART_SETTLE_S:
        return None                                   # a memory stop: let the memory come back first
    RESTARTS[:] = [t for t in RESTARTS if now - t < 3600]
    h, wait = host_health(), None
    if len(RESTARTS) >= MAX_RESTARTS_PER_HOUR and now - RESTARTS[-1] < RESTART_BACKOFF_S:
        wait = f"{MAX_RESTARTS_PER_HOUR} restarts in the last hour - next try {int(RESTART_BACKOFF_S // 60)} min after the last"
    elif h["mem_available_gb"] < RESTART_MIN_GB:
        wait = f"only {h['mem_available_gb']} GB RAM available (needs {RESTART_MIN_GB} GB)"
        if down >= FREE_MEM_AFTER_S and not DOWN["freed"]:
            DOWN["freed"] = True
            print(f"[ds] supervisor: {wait} - freeing memory: {free_memory()}", flush=True)
            h = host_health()
            if h["mem_available_gb"] >= RESTART_MIN_GB:
                wait = None                           # enough now: start at once
    elif (h["temp_c"] or 0) > 80:
        wait = f"Jetson too hot ({h['temp_c']} °C)"
    elif h["free_disk_gb"] < 5:
        wait = f"only {h['free_disk_gb']} GB free disk"
    if wait:
        if now - DOWN["said"] >= 600:
            DOWN["said"] = now
            print(f"[ds] supervisor: pipeline down {int(down // 60)} min after '{why}', waiting: {wait}", flush=True)
        return None
    RESTARTS.append(now)
    p, lf = launch()
    DOWN.update(since=None, freed=False)
    print(f"[ds] supervisor: pipeline started again after '{why}' (down {int(down)} s, "
          f"{h['mem_available_gb']} GB RAM available; pid {p.pid}, {lf.name})", flush=True)
    return p


def nightly_restart(now: Optional[datetime] = None) -> bool:
    """once a night at the time set on the Pipeline tab (within 10 min, also after a dashboard restart): a running
    pipeline is stopped cleanly and started again — frees the memory a long run collects (camera reconnects). Never
    during an action, never when the user stopped it (as Workplace Analytics)."""
    now = now or datetime.now()
    at_s = (load_config().get("nightly_restart") or "").strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at_s):
        return False
    at = datetime.combine(now.date(), datetime.strptime(at_s, "%H:%M").time())
    if not at <= now < at + timedelta(minutes=10):
        return False
    if (read_json(NIGHTLY_FILE, {}) or {}).get("day") == now.date().isoformat():
        return False
    write_atomic(NIGHTLY_FILE, json.dumps({"day": now.date().isoformat(), "at": now.isoformat(timespec="seconds")}))
    if not intent() or not pid_alive() or (JOB and JOB.status == "running"):
        return False
    print(f"[ds] nightly restart: stopping the pipeline cleanly", flush=True)
    stop_pipeline()
    p, lf = launch()
    print(f"[ds] nightly restart: pipeline started again (pid {p.pid}, {lf.name})", flush=True)
    return True


def supervisor():
    while True:
        time.sleep(10)
        try:
            nightly_restart()
        except Exception as e:
            print(f"[ds] nightly restart: {e!r}", flush=True)
        try:
            supervise_once()
        except Exception as e:
            print(f"[ds] supervisor: {e!r}", flush=True)
        try:
            auto_landing_tick()
        except Exception as e:
            print(f"[ds] landing memory (automatic): {e!r}", flush=True)


def start():
    for d in (DS, RUN, ENGINES, USER_MODELS, FRAMES, LOGS):
        d.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=supervisor, daemon=True, name="ds-supervisor").start()


def local_stop():
    """the container / Jetson shuts down: stop the pipeline cleanly, keep the intent (it starts again afterwards)"""
    stop_pipeline()


# ════════════════════════════════════════════════════════════════════════════
# API (/api/ds/*: the Trinetra team only — access.py)
# ════════════════════════════════════════════════════════════════════════════
async def _body(request: Request) -> dict:
    import security
    try:
        b = security.parse_json_object(await request.body())
    except Exception:
        raise HTTPException(422, "Invalid request")
    if not isinstance(b, dict):
        raise HTTPException(422, "Invalid request")
    return b


def _cfg_out(cfg: dict) -> dict:
    return {**cfg, "models": list_models(), "max_cameras": MAX_CAMERAS,
            "sample_videos": sorted(str(p) for p in Path(SAMPLE_VIDEOS).glob("*.mp4")) if _exists(SAMPLE_VIDEOS) else []}


@router.get("/api/ds/status")
def api_status():
    cfg = load_config()
    st, pid = running_state(), pid_alive()
    streams = [s for s in cfg["streams"] if s["enabled"]]
    model = model_by_name(cfg["model"])
    plan = engine_plan(model, len(streams)) if model and streams else None
    if plan:
        plan["ready"] = Path(plan["file"]).is_file()
    return {"available": available(), "running": bool(pid), "pid": pid, "intent": intent(), "state": st,
            "exit_reason": exit_reason(), "health": host_health(), "job": JOB.summary() if JOB else None,
            "model": model["name"] if model else None, "engine": plan, "cameras": len(streams),
            "zones_drawn": sorted(c for c, z in load_zones().items() if z and (z.get("line") or Z.regions(z))),
            "throw_cameras": [s["name"] for s in streams if s.get("throw")],
            "throw_no_band": [s["name"] for s in streams if s.get("throw") and not Z.regions(load_zones().get(s["name"]) or {}, "band")],
            "classes": cfg.get("classes") or []}


# ─── landing memory (PatchCore, step E) ──────────────────────────────────────────────────────────────────────────
def _captures_root() -> str:
    import captures                                   # (captures imports this module: imported here, when needed)
    return str(captures.ROOT)


def landing_status() -> list:
    """per camera with a landing zone: zones (and their side), Normal frames day / night, the memory of each mode, and
    what the landing worker says now"""
    from pipeline import bank as BK
    zones, root = load_zones(), _captures_root()
    live = (read_json(LANDING_STATE, {}) or {}).get("cameras") or {} if pid_alive() else {}
    out = []
    for s in load_config()["streams"]:
        z = zones.get(s["name"]) or {}
        if not Z.ground_regions(z):
            continue
        st = BK.status(s["name"], z, root, str(BANKS))
        st["now"] = live.get(s["name"])
        st["enabled"] = s["enabled"]
        try:
            import captures
            st["collecting"], st["take"] = captures.collecting(s["name"]), captures.take_state(s["name"])
        except Exception as e:                        # (never keeps the card from showing)
            print(f"[ds] landing card: {e!r}", flush=True)
        out.append(st)
    return out


def build_landing(job: Job, cam: str):
    """the camera's day and night memory from its Normal frames — pipeline/bank.py in its own process (GPU), the
    pipeline keeps running; the landing worker picks the new memory up by itself"""
    zf = RUN / f"zones_bank_{cam}.json"
    RUN.mkdir(parents=True, exist_ok=True)
    write_atomic(zf, json.dumps({cam: load_zones().get(cam) or {}}))
    h = host_health()
    if h["mem_available_gb"] < 1.2:
        raise RuntimeError(f"only {h['mem_available_gb']} GB RAM available (< 1.2 GB): try again later")
    job.log(f"building the landing memory of {cam} (day and night, from its Normal frames) — the pipeline keeps running")
    p = subprocess.Popen([PY, "-u", str(APP / "bank.py"), "build", "--camera", cam, "--zones", str(zf), "--captures",
                          _captures_root(), "--out", str(BANKS)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, cwd=str(APP), env={**os.environ, "TRINETRA_DATA": str(DATA)})
    res = None
    for line in p.stdout:
        line = line.rstrip()
        if line.startswith("RESULT "):
            try:
                res = json.loads(line[7:])
            except ValueError:
                pass
            continue
        if line:
            job.log(line[9:] if re.match(r"^\d\d:\d\d:\d\d ", line) else line)
        if job.cancel:
            p.kill()
            raise RuntimeError("cancelled")
    code = p.wait()
    try:
        zf.unlink()
    except OSError:
        pass
    if code == 2:
        raise RuntimeError("no memory built: not enough Normal frames yet (at least 20 of day or of night)")
    if code or not res or res.get("error"):
        raise RuntimeError((res or {}).get("error") or f"the build stopped (code {code})")
    built = [m for m, v in res["modes"].items() if v.get("built")]
    job.log(f"landing memory ready ({' + '.join(built)}); the landing detection uses it within a few seconds" +
            ("" if pid_alive() else " once the pipeline runs"))


LAND_JOB: Optional[Job] = None                       # its own slot: a 10-minute build never blocks Start / Stop
# Automatic builds (28 Nov 2026, the user's wish: zones edited → the memory follows by itself):
#   a landing zone added or moved (saved zones)   → built AUTO_DELAY_S later (another save meanwhile: later again)
#   a Normal-frames recording finished / stopped  → built again with all its frames (forced)
#   every AUTO_CHECK_S: a camera whose memory does not cover its zones, or has none while it has enough Normal frames
#   and no Normal-frames recording runs for it    → built (at most once per AUTO_RETRY_S per camera if it fails)
# A zone REMOVED needs no build: the worker keeps watching the zones the memory covers (bank.covered).
AUTO_DELAY_S, AUTO_CHECK_S, AUTO_RETRY_S = 60, 60, 1800
AUTO = {"pending": {}, "last": {}, "checked": 0.0}     # camera → {"due", "reason", "force"} · camera → last auto start


def schedule_landing_build(cam: str, reason: str, delay: float = AUTO_DELAY_S, force: bool = False):
    AUTO["pending"][cam] = {"due": time.time() + delay, "reason": reason,
                            "force": force or (AUTO["pending"].get(cam) or {}).get("force", False)}
    print(f"[ds] landing memory of {cam}: built by itself in {int(delay)} s ({reason})", flush=True)


def _recording_normal(cam: str) -> bool:
    try:
        import captures
        for c in captures._caps():
            m = captures._read(c / "capture.json") or {}
            if m.get("kind") == "normal" and m.get("state") in ("recording", "scheduled") and cam in (m.get("cameras") or []):
                return True
    except Exception:
        pass
    return False


def _needs_build(st: dict) -> Optional[str]:
    """why this camera's memory should be built now (None: it is fine, or it cannot be built yet)"""
    from pipeline import bank as BK
    can = [m for m in ("day", "night") if st["frames"][m] >= BK.DEFAULTS["min_images"]]
    if not can or not st["zones"]:
        return None
    for m in can:
        mm = st["modes"].get(m)
        if mm and mm.get("missing"):
            return f"landing zone(s) {', '.join(mm['missing'])} not in the {m} memory yet"
    if any(m not in st["modes"] for m in can) and not _recording_normal(st["camera"]):
        return f"enough Normal frames for a {' + '.join(m for m in can if m not in st['modes'])} memory"
    return None


def auto_landing_tick(now: Optional[float] = None):
    """runs in the supervisor (every 10 s): start a due automatic build when no build runs"""
    now = now or time.time()
    if now - AUTO["checked"] >= AUTO_CHECK_S:
        AUTO["checked"] = now
        for st in landing_status():
            why = _needs_build(st)
            if why and st["camera"] not in AUTO["pending"] and now - AUTO["last"].get(st["camera"], 0) >= AUTO_RETRY_S:
                schedule_landing_build(st["camera"], why, 5)
    if LAND_JOB and LAND_JOB.status == "running" or not available():
        return
    for cam, p in sorted(AUTO["pending"].items(), key=lambda kv: kv[1]["due"]):
        if p["due"] > now:
            continue
        AUTO["pending"].pop(cam, None)
        st = next((x for x in landing_status() if x["camera"] == cam), None)
        why = _needs_build(st) if st else None
        if st and (why or (p["force"] and any(st["frames"][m] >= 20 for m in ("day", "night")))):
            AUTO["last"][cam] = now
            try:
                start_land_job(cam, by=f"automatically: {why or p['reason']}")
            except HTTPException:
                schedule_landing_build(cam, p["reason"], 30, p["force"])
        return                                        # one at a time


def start_land_job(cam: str, by: str = "") -> Job:
    global LAND_JOB
    with _lock:
        if LAND_JOB and LAND_JOB.status == "running":
            raise HTTPException(409, f"Busy: {LAND_JOB.action} is still running")
        LAND_JOB = job = Job(f"landing memory {cam}")
    if by:
        job.log(f"started {by}")

    def run():
        try:
            build_landing(job, cam)
            job.status = "done"
        except Exception as e:
            job.status, job.error = "failed", str(e)
            job.log(f"FAILED: {e}")
        job.ended = datetime.now().isoformat(timespec="seconds")
    threading.Thread(target=run, daemon=True, name="ds-landing").start()
    return job


@router.get("/api/ds/landing")
def api_landing():
    return {"cameras": landing_status(), "job": LAND_JOB.summary() if LAND_JOB else None,
            "pending": {c: {"in_s": max(0, round(p["due"] - time.time())), "reason": p["reason"]} for c, p in AUTO["pending"].items()}}


@router.post("/api/ds/landing/build")
async def api_landing_build(request: Request):
    body = await _body(request)
    cam = str(body.get("camera") or "")
    cfg = load_config()
    if cam not in {s["name"] for s in cfg["streams"]}:
        raise HTTPException(404, "Unknown camera")
    if not Z.ground_regions(load_zones().get(cam) or {}):
        raise HTTPException(400, f"{cam} has no area for the landing memory: on Perimeter zones, tick \"Also watch the ground\" on its outside / inside region (or draw a landing zone)")
    if not available():
        raise HTTPException(400, "DeepStream / the GPU is not available here")
    AUTO["pending"].pop(cam, None)
    job = start_land_job(cam, by=f"by {request.state.ident.get('username', '?') if hasattr(request.state, 'ident') else '?'}")
    request.state.audit_target = cam
    return job.summary()


@router.get("/api/ds/config")
def api_config():
    return _cfg_out(load_config())


@router.put("/api/ds/config")
async def api_config_save(request: Request):
    try:
        cfg = check_config(await _body(request))
    except ValueError as e:
        raise HTTPException(400, str(e))
    write_atomic(CONFIG, json.dumps(cfg, indent=1))
    names = {s["name"] for s in cfg["streams"]}
    z = load_zones()
    if any(k not in names for k in z):                # zones of cameras that are gone
        write_atomic(ZONES, json.dumps({k: v for k, v in z.items() if k in names}, indent=1))
    request.state.audit_target = f"{len(cfg['streams'])} camera(s)"
    return {**_cfg_out(cfg), "restart_needed": bool(pid_alive())}


@router.post("/api/ds/probe")
async def api_probe(request: Request):
    body = await _body(request)
    uri, tr = str(body.get("uri", "")).strip(), "udp" if body.get("transport") == "udp" else "tcp"
    if not re.match(r"^(rtsp|rtsps)://\S+$|^file:///\S+$", uri):
        raise HTTPException(400, "The address starts with rtsp:// or file:///")
    if uri.startswith("file://") and (".." in uri or not re.search(r"\.(mp4|mkv|avi|mov|h264|h265|264|265|ts|m4v)$", uri, re.I)):
        raise HTTPException(400, "A video file (.mp4, .mkv, .avi, .mov, .h264, .h265, .ts)")
    import asyncio
    r = await asyncio.to_thread(probe, uri, tr)
    if r.get("ok") and body.get("picture"):          # Test connection on the Add camera dialog: the camera's picture too
        r["image"] = await asyncio.to_thread(probe_picture, uri, tr)
    return r


def probe_picture(uri: str, transport: str) -> Optional[str]:
    """one picture of a camera being added (960 px wide) as a data: URL — never kept on disk"""
    import base64
    FRAMES.mkdir(parents=True, exist_ok=True)
    out = FRAMES / f".probe-{uuid.uuid4().hex[:10]}.jpg"
    try:
        with _SNAP_SEM:
            r = _helper(SNAP_GI, [uri, transport, str(out), "12"], 30)
        if r.get("ok") and out.is_file():
            return "data:image/jpeg;base64," + base64.b64encode(out.read_bytes()).decode()
    finally:
        out.unlink(missing_ok=True)
    return None


@router.get("/api/ds/zones/{cam}")
def api_zone(cam: str):
    return load_zones().get(cam) or {"line": [], "outside": None, "perimeters": [], "alert": [], "ignore": []}


@router.put("/api/ds/zones/{cam}")
async def api_zone_save(cam: str, request: Request):
    """the Trinetra team (DeepStream page) saves the zone as drawn; anyone else (the client's editor, Alerts → Regions)
    keeps the team's near / band / landing regions and the counting lines as they are. Decided by who is signed in,
    never by the request (4 Dec 2026: the old ?team= flag defaulted to the team's way)"""
    ident = getattr(request.state, "ident", None) or {}
    team = ident.get("role") == "support"
    if cam not in {s["name"] for s in load_config()["streams"]}:
        raise HTTPException(404, "No such camera")
    z = load_zones()
    try:
        body = await _body(request)
        zone = Z.clean(body if team else Z.keep_team_regions(body, z.get(cam) or {}))
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    from pipeline import bank as BK
    z[cam] = zone
    write_atomic(ZONES, json.dumps(z, indent=1))     # a running pipeline reads it again within 10 s
    lay = BK.landing_layout(zone)
    metas = [m for m in (BK.read_meta(str(BANKS), cam, md) for md in ("day", "night")) if m]
    if lay["tiles"] and any(BK.covered(lay, m.get("tiles"))[1] for m in metas):
        schedule_landing_build(cam, "landing zones added or moved")     # only a zone the memory does not cover yet
    elif not any(BK.covered(lay, m.get("tiles"))[1] for m in metas):
        AUTO["pending"].pop(cam, None)                # (a zone added then removed again: nothing left to build)
    return {"ok": True, "zone": zone, "applied": "within 10 s" if pid_alive() else "at the next start"}


@router.get("/api/ds/frame/{cam}")
async def api_frame(cam: str, refresh: int = 0):
    """the camera's picture for drawing / Live view: the running pipeline's frame (2 s old at most), else the saved
    one, else (or refresh=1 while stopped) a new one grabbed from the camera"""
    s = next((x for x in load_config()["streams"] if x["name"] == cam), None)
    if not s:
        raise HTTPException(404, "No such camera")
    live = SNAPS / f"{cam}.clean.jpg"                 # the running pipeline's frame WITHOUT its drawings (the editor draws)
    if pid_alive() and live.is_file() and time.time() - live.stat().st_mtime < 30:
        return FileResponse(live, headers={"Cache-Control": "no-store"})
    saved = FRAMES / f"{cam}.jpg"
    if refresh or not saved.is_file():
        import asyncio
        r = await asyncio.to_thread(grab_frame, s)
        if not r.get("ok") and not saved.is_file():
            raise HTTPException(502, f"No picture from {cam}: {r.get('error')}")
    return FileResponse(saved, headers={"Cache-Control": "no-store"})


@router.get("/api/ds/live/{cam}")
def api_live(cam: str):
    """Live view: the running pipeline's annotated frame (zones + boxes)"""
    live = SNAPS / f"{cam}.jpg"
    if not CAM_RE.match(cam) or not live.is_file():
        raise HTTPException(404, "No live frame (the pipeline is not running, or this camera has no frames yet)")
    return FileResponse(live, headers={"Cache-Control": "no-store"})


@router.post("/api/ds/start")
def api_start(request: Request):
    request.state.audit_target = "start"
    return start_job("start", do_start).summary()


@router.post("/api/ds/stop")
def api_stop(request: Request):
    request.state.audit_target = "stop"
    if JOB and JOB.status == "running":           # e.g. an engine build: cancelled, and the pipeline stays off
        JOB.cancel = True
        set_intent(False, "stopped on the DeepStream page")
        return {"action": JOB.action, "status": "cancelling", "lines": JOB.lines[-20:] + ["cancelling …"]}
    return start_job("stop", do_stop).summary()


@router.post("/api/ds/build")
def api_build(request: Request):
    request.state.audit_target = "build engine"
    return start_job("build engine", do_build).summary()


@router.get("/api/ds/job")
def api_job():
    return JOB.summary() if JOB else {"status": None, "lines": []}


@router.get("/api/ds/log")
def api_log(kind: str = "pipeline", lines: int = 200):
    files = sorted(LOGS.glob("engine_build_*.log")) if kind == "engine" else pipeline_logs()
    if not files:
        return {"file": None, "text": ""}
    text = read_tail(files[-1], 120_000).splitlines()[-max(10, min(lines, 2000)):]
    return {"file": files[-1].name, "text": "\n".join(text)}
