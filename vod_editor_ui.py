#!/usr/bin/env python3
"""
VOD Editor UI — browser-based front end for the pure-Python editing pipeline.

Run:     python vod_editor_ui.py
         (opens http://127.0.0.1:<port> automatically)

The heavy lifting lives in pipeline.py (no bash, no auto-editor). This module is the
Flask layer: a real job queue with a single worker thread, per-job log streaming over
SSE, and process-tree cancellation.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from queue import Queue

try:
    from flask import Flask, Response, jsonify, request, stream_with_context
except ImportError:
    print("\n  Flask is required.  Install it with:\n\n    pip install flask\n")
    sys.exit(1)

import platform_win as platform
from ffmpeg_locate import ffmpeg_path, ffprobe_path
from pipeline import (CancelledError, JobIO, Pipeline, Settings,
                      default_output_for)

DEFAULT_PORT = 7890

app = Flask(__name__)


# ════════════════════════════════════════════════════════════════════════════
# Job + queue
# ════════════════════════════════════════════════════════════════════════════
class Job:
    """One unit of work (edit-and-master, or merge-only) with its own log + state."""

    def __init__(self, kind, inputs, output, settings, merge_loudnorm=False):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind                      # "process" | "merge"
        self.inputs = inputs
        self.output = output
        self.settings = settings              # Settings
        self.merge_loudnorm = merge_loudnorm
        self.status = "queued"                # queued|running|done|failed|cancelled
        self.progress = 0
        self.progress_label = ""
        self.error = ""
        self.created = time.time()
        self.started = None
        self.finished = None
        self.log = deque(maxlen=8000)
        self.cancel = threading.Event()
        self._proc = None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self.version = 0                      # bumped on any change -> wakes SSE waiters

    # ---- mutation (each bumps version under the condition) ----
    def _bump(self):
        self.version += 1
        self._cond.notify_all()

    def add_log(self, line):
        with self._cond:
            self.log.append(line)
            self._bump()

    def set_progress(self, pct, label=""):
        with self._cond:
            self.progress = max(self.progress, int(pct))
            if label:
                self.progress_label = label
            self._bump()

    def set_status(self, status, error=""):
        with self._cond:
            self.status = status
            if error:
                self.error = error
            if status == "running" and self.started is None:
                self.started = time.time()
            if status in ("done", "failed", "cancelled"):
                self.finished = time.time()
            self._bump()

    def set_proc(self, proc):
        with self._lock:
            self._proc = proc

    def request_cancel(self):
        self.cancel.set()
        with self._lock:
            proc = self._proc
        if proc is not None:
            platform.kill_proc_tree(proc)
        with self._cond:
            self._bump()

    # ---- views ----
    def io(self):
        return JobIO(log=self.add_log, progress=self.set_progress,
                     cancel=self.cancel, on_proc=self.set_proc)

    def snapshot(self):
        return {
            "id": self.id,
            "kind": self.kind,
            "inputs": [os.path.basename(p) for p in self.inputs],
            "output": self.output,
            "output_name": os.path.basename(self.output),
            "status": self.status,
            "progress": self.progress,
            "progress_label": self.progress_label,
            "error": self.error,
            "created": self.created,
            "started": self.started,
            "finished": self.finished,
        }


class JobQueue:
    """FIFO queue drained by a single worker thread (sequential = correct for encodes)."""

    def __init__(self):
        self._jobs = {}
        self._order = []
        self._q: Queue = Queue()
        self._lock = threading.Lock()
        threading.Thread(target=self._run_loop, daemon=True).start()

    def submit(self, job: Job) -> str:
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
        self._q.put(job.id)
        return job.id

    def get(self, job_id) -> "Job | None":
        with self._lock:
            return self._jobs.get(job_id)

    def list(self):
        with self._lock:
            return [self._jobs[i].snapshot() for i in self._order]

    def cancel(self, job_id):
        job = self.get(job_id)
        if job:
            job.request_cancel()

    def shutdown(self):
        """Cancel every active job and kill its ffmpeg process tree.

        Called on window close: on Windows a child ffmpeg.exe outlives its parent,
        and because it runs from the install folder it would keep that folder locked
        ("can't delete, still in use"). Killing the tree here releases the lock.
        """
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.status in ("running", "queued"):
                job.request_cancel()

    def _run_loop(self):
        while True:
            job_id = self._q.get()
            job = self.get(job_id)
            if job is None or job.cancel.is_set():
                if job:
                    job.set_status("cancelled")
                continue
            self._execute(job)

    def _execute(self, job: Job):
        job.set_status("running")
        try:
            pipe = Pipeline(job.settings, job.io())
            with platform.PreventSleep():
                if job.kind == "merge":
                    pipe.merge_only(job.inputs, job.output,
                                    normalize_loudness=job.merge_loudnorm)
                else:
                    pipe.process(job.inputs, job.output)
            job.set_status("done")
        except CancelledError:
            job.add_log("[i] Job cancelled by user.")
            job.set_status("cancelled")
        except Exception as exc:
            job.add_log(f"[!] Error: {exc}")
            job.set_status("failed", error=str(exc))


JOBS = JobQueue()


# ════════════════════════════════════════════════════════════════════════════
# Helpers
# ════════════════════════════════════════════════════════════════════════════
def _validate_inputs(file_paths):
    if not file_paths:
        return "No files provided"
    for fp in file_paths:
        if not os.path.isfile(fp):
            return f"File not found: {fp}"
    return None


def _merge_output_path(first_input):
    p = Path(first_input)
    return str(p.with_name(f"{p.stem}_Merged.mp4"))


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


# ════════════════════════════════════════════════════════════════════════════
# Routes
# ════════════════════════════════════════════════════════════════════════════
@app.route("/")
def index():
    return HTML, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/pick-files", methods=["POST"])
def pick_files():
    return jsonify(platform.pick_files())


@app.route("/pick-folder", methods=["POST"])
def pick_folder():
    return jsonify(platform.pick_folder())


@app.route("/run", methods=["POST"])
def run_process():
    data = request.get_json(force=True) or {}
    file_paths = data.get("files", [])
    err = _validate_inputs(file_paths)
    if err:
        return jsonify({"error": err}), 400
    raw_settings = data.get("settings", {})
    _save_settings(raw_settings)
    settings = Settings.from_dict(raw_settings)
    output = default_output_for(file_paths[0])
    job = Job("process", file_paths, output, settings)
    return jsonify({"job_id": JOBS.submit(job)})


@app.route("/merge", methods=["POST"])
def run_merge():
    data = request.get_json(force=True) or {}
    file_paths = data.get("files", [])
    err = _validate_inputs(file_paths)
    if err:
        return jsonify({"error": err}), 400
    raw_settings = data.get("settings", {})
    _save_settings(raw_settings)
    settings = Settings.from_dict(raw_settings)
    output = _merge_output_path(file_paths[0])
    job = Job("merge", file_paths, output, settings,
              merge_loudnorm=bool(data.get("merge_loudnorm", False)))
    return jsonify({"job_id": JOBS.submit(job)})


@app.route("/jobs")
def jobs():
    return jsonify({"jobs": JOBS.list()})


@app.route("/stop/<job_id>", methods=["POST"])
def stop(job_id):
    JOBS.cancel(job_id)
    return jsonify({"ok": True})


@app.route("/reveal", methods=["POST"])
def reveal():
    path = (request.get_json(force=True) or {}).get("path", "")
    platform.reveal(path)
    return jsonify({"ok": True})


# ════════════════════════════════════════════════════════════════════════════
# Settings persistence
# ════════════════════════════════════════════════════════════════════════════
def _settings_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return base / "VOD Editor" / "settings.json"


def _load_saved_settings() -> dict:
    p = _settings_path()
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_settings(settings_dict: dict):
    p = _settings_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(settings_dict, indent=2), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


@app.route("/settings")
def get_settings():
    return jsonify(_load_saved_settings())


# ════════════════════════════════════════════════════════════════════════════
# Frame extractor (for ignore-region picker)
# ════════════════════════════════════════════════════════════════════════════
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@app.route("/frame")
def frame():
    path = request.args.get("path", "").strip()
    if not path or not os.path.isfile(path):
        return jsonify({"error": "file not found"}), 400

    # Get original video dimensions via ffprobe
    video_w, video_h = 1920, 1080
    try:
        probe = subprocess.run(
            [ffprobe_path(), "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=10,
            creationflags=_NO_WINDOW,
        )
        parts = probe.stdout.strip().split(",")
        if len(parts) >= 2:
            video_w, video_h = int(parts[0]), int(parts[1])
    except Exception:
        pass

    # Extract a single frame as PNG via ffmpeg (write to temp file — avoids pipe quirks on Windows)
    import tempfile
    fd, tmp_png = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    last_stderr = ""
    try:
        for seek in ("3", "1", "0"):          # fall back to earlier timestamps if needed
            result = subprocess.run(
                [ffmpeg_path(), "-y", "-ss", seek, "-i", path, "-vframes", "1",
                 "-vf", "scale=1280:-2",      # -2 keeps aspect ratio with even dimensions
                 tmp_png],
                capture_output=True, timeout=30,
                creationflags=_NO_WINDOW,
            )
            last_stderr = result.stderr.decode("utf-8", errors="replace")
            if result.returncode == 0 and os.path.getsize(tmp_png) > 0:
                break
        else:
            app.logger.error("ffmpeg frame extract failed:\n%s", last_stderr)
            return jsonify({"error": "ffmpeg failed", "detail": last_stderr[-1200:]}), 500

        with open(tmp_png, "rb") as fh:
            png_data = fh.read()
        resp = Response(png_data, mimetype="image/png")
        resp.headers["X-Video-Width"] = str(video_w)
        resp.headers["X-Video-Height"] = str(video_h)
        resp.headers["Access-Control-Expose-Headers"] = "X-Video-Width, X-Video-Height"
        return resp
    except Exception as exc:
        app.logger.exception("frame endpoint exception")
        return jsonify({"error": str(exc)}), 500
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass


@app.route("/stream/<job_id>")
def stream(job_id):
    job = JOBS.get(job_id)
    if job is None:
        return jsonify({"error": "no such job"}), 404

    def generate():
        yield _sse({"type": "snapshot", **job.snapshot()})
        sent = 0
        last_version = -1
        while True:
            with job._cond:
                job._cond.wait_for(lambda: job.version != last_version, timeout=15)
                last_version = job.version
                lines = list(job.log)
                status, progress = job.status, job.progress
                label, error = job.progress_label, job.error
            start = sent if sent <= len(lines) else 0
            new = lines[start:]
            sent = len(lines)
            for ln in new:
                yield _sse({"type": "log", "line": ln})
            yield _sse({"type": "progress", "progress": progress,
                        "label": label, "status": status})
            if status in ("done", "failed", "cancelled"):
                yield _sse({"type": "done", "status": status,
                            "error": error, "output": job.output})
                break
            if not new:
                yield _sse({"type": "heartbeat"})

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ════════════════════════════════════════════════════════════════════════════
# HTML
# ════════════════════════════════════════════════════════════════════════════
HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>VOD Editor</title>
<style>
:root {
  /* Base: dark aged parchment / leather */
  --bg:#0d0900; --surf:#1c1408; --surf2:#271c0b; --border:#3e2c10;
  /* MTG five-color accents — Blue (primary), Gold/White, Cyan, Green, Red */
  --purple:#1a69b0; --purple2:#5a9fd4; --gold:#c8a830; --cyan:#2ab4cc;
  --green:#28924a; --red:#c83c2c;
  /* Warm parchment text */
  --text:#e8d9b4; --muted:#9c8060; --dim:#6a5030;
}
* { box-sizing:border-box; margin:0; padding:0; }
body { background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; min-height:100vh; }
::-webkit-scrollbar { width:5px; height:5px; }
::-webkit-scrollbar-track { background:transparent; }
::-webkit-scrollbar-thumb { background:var(--border); border-radius:3px; }
code { font-size:11px; background:var(--surf2); padding:1px 5px; border-radius:4px; }

.card  { background:var(--surf);  border:1px solid var(--border); border-radius:14px; }
.card2 { background:var(--surf2); border:1px solid var(--border); border-radius:10px; }
.drop-active { border-color:var(--purple) !important; box-shadow:0 0 0 2px rgba(26,105,176,.25); }

.inp { width:100%; background:var(--surf2); border:1px solid var(--border); border-radius:8px;
       padding:7px 11px; font-size:13px; color:var(--text); outline:none; transition:border-color .15s; }
.inp:focus { border-color:var(--purple); }
select.inp { cursor:pointer; }

.btn-run { background:var(--purple); color:#fff; border:none; border-radius:10px; padding:12px 20px;
           font-size:14px; font-weight:600; cursor:pointer; transition:background .15s, transform .08s; flex:1; }
.btn-run:hover:not(:disabled) { background:#154e90; }
.btn-run:active:not(:disabled) { transform:scale(.97); }
.btn-run:disabled { background:var(--surf2); color:var(--dim); cursor:not-allowed; }

.btn-ghost { background:transparent; color:var(--muted); border:1px solid var(--border); border-radius:8px;
             padding:5px 12px; font-size:12px; cursor:pointer; transition:color .15s, border-color .15s; }
.btn-ghost:hover { color:var(--text); border-color:var(--purple2); }
.btn-ghost:disabled { opacity:.4; cursor:not-allowed; }
.btn-danger { color:var(--red); border-color:#7f1d1d; }
.btn-danger:hover { color:#fff; background:#5c1010; border-color:#7f1d1d; }

.file-row { background:var(--surf2); border:1px solid var(--border); border-radius:9px; padding:9px 12px;
            display:flex; align-items:center; gap:10px; transition:border-color .12s; }
.file-row:hover { border-color:var(--purple2); }
.file-row.drag-over { border-color:var(--purple); background:#081828; }
.file-row.dragging { opacity:.4; }

#log { font-family:"SF Mono","Menlo","Consolas","Fira Code",monospace; font-size:11.5px; line-height:1.65;
       background:#060400; border:1px solid var(--border); border-radius:12px; padding:14px 16px;
       overflow-y:auto; height:560px; }
.l-step{color:var(--purple2);font-weight:600;} .l-info{color:var(--muted);} .l-warn{color:var(--gold);}
.l-err{color:var(--red);} .l-prog{color:var(--cyan);} .l-ok{color:var(--green);} .l-def{color:#7a859a;}

.prog-track { height:4px; background:var(--border); border-radius:2px; overflow:hidden; }
.prog-fill  { height:100%; background:var(--purple); border-radius:2px; width:0; transition:width .4s ease; }

.badge { display:inline-flex; align-items:center; gap:5px; padding:3px 9px; border-radius:20px; font-size:10.5px; font-weight:500; }
.b-queued{background:var(--surf2);color:var(--muted);border:1px solid var(--border);}
.b-running{background:#081828;color:var(--purple2);border:1px solid var(--purple);}
.b-done{background:#031a08;color:var(--green);border:1px solid #145228;}
.b-failed{background:#1a0605;color:var(--red);border:1px solid #6b1410;}
.b-cancelled{background:var(--surf2);color:var(--muted);border:1px solid var(--border);}
.b-idle{background:var(--surf2);color:var(--dim);border:1px solid var(--border);}

@keyframes spin { to { transform:rotate(360deg); } }
.spin { display:inline-block; animation:spin 1s linear infinite; }

.layout { max-width:1180px; margin:0 auto; padding:20px 22px; display:grid; grid-template-columns:1fr 1fr; gap:20px; }
@media (max-width:820px){ .layout { grid-template-columns:1fr; } }
.section-label { font-size:11px; font-weight:600; color:var(--dim); text-transform:uppercase; letter-spacing:.07em; }

.job-row { border:1px solid var(--border); border-radius:9px; padding:9px 11px; cursor:pointer; transition:border-color .12s; }
.job-row:hover { border-color:var(--purple2); }
.job-row.active { border-color:var(--purple); background:#081828; }
.seg-toggle { display:flex; gap:0; background:var(--surf2); border:1px solid var(--border); border-radius:9px; padding:3px; }
.seg-toggle button { flex:1; border:none; background:none; color:var(--muted); font-size:12px; font-weight:600;
                     padding:7px; border-radius:6px; cursor:pointer; transition:.12s; }
.seg-toggle button.on { background:var(--purple); color:#fff; }
</style>
</head>
<body>
<div id="tip-bubble"></div>

<header style="border-bottom:1px solid var(--border);background:#080500;padding:13px 22px;">
  <div style="max-width:1180px;margin:auto;display:flex;align-items:center;gap:12px;">
    <div style="width:32px;height:32px;border-radius:9px;background:linear-gradient(135deg,#1a69b0,#5c2a8e);display:flex;align-items:center;justify-content:center;font-size:15px;flex-shrink:0;">▶</div>
    <div>
      <div style="font-weight:700;font-size:15px;">VOD Editor</div>
      <div style="font-size:11px;color:var(--dim);">MTGO Video Processor for YouTube</div>
    </div>
    <div style="margin-left:auto;"><span id="queue-badge" class="badge b-idle">● Idle</span></div>
  </div>
</header>

<div class="layout">

  <!-- LEFT -->
  <div style="display:flex;flex-direction:column;gap:16px;">

    <!-- Mode -->
    <div class="seg-toggle">
      <button id="mode-edit" class="on" onclick="setMode('edit')">Edit &amp; Master</button>
      <button id="mode-merge" onclick="setMode('merge')">Merge clips only</button>
    </div>

    <!-- Files -->
    <div id="files-card" class="card" style="padding:16px;">
      <div style="display:flex;align-items:center;margin-bottom:14px;">
        <span class="section-label" style="flex:1;">Input Files</span>
        <button id="pick-btn" class="btn-ghost" onclick="pickFiles()">+ Add Files…</button>
      </div>
      <ul id="file-list" style="list-style:none;display:flex;flex-direction:column;gap:8px;"></ul>
      <div id="empty-hint" style="text-align:center;padding:24px 0;color:var(--dim);font-size:13px;">
        <div style="font-size:26px;margin-bottom:7px;opacity:.5;">🎬</div>
        <div>No files selected</div>
        <div style="font-size:11px;margin-top:3px;">Drag video files here, or click "+ Add Files…"</div>
      </div>
      <div id="merge-note" style="display:none;font-size:11px;color:var(--purple2);margin-top:10px;">
        Merge mode: files are stitched into one continuous video in the order shown (no cutting).
      </div>
    </div>

    <!-- Settings -->
    <div class="card" style="overflow:hidden;">
      <button onclick="toggleSettings()" style="width:100%;padding:13px 16px;background:none;border:none;cursor:pointer;display:flex;align-items:center;gap:8px;color:var(--muted);">
        <span class="section-label">Settings</span>
        <svg id="settings-arrow" width="13" height="13" fill="none" stroke="currentColor" viewBox="0 0 24 24" style="margin-left:auto;transition:transform .2s;"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7"/></svg>
      </button>
      <div id="settings-panel" style="display:none;padding:0 16px 16px;border-top:1px solid var(--border);">
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:14px;">
          <div><label class="lbl">Frame Rate</label>
            <select id="s-fps" class="inp">
              <option value="24000/1001">23.976</option>
              <option value="24">24</option>
              <option value="25">25</option>
              <option value="30000/1001" selected>29.97</option>
              <option value="30">30</option>
              <option value="50">50</option>
              <option value="60000/1001">59.94</option>
              <option value="60">60</option>
            </select></div>
          <div><label class="lbl">Audio Mode</label>
            <select id="s-audio-mode" class="inp">
              <option value="stereo">Stereo</option>
              <option value="mono_left">Mono – Left channel</option>
              <option value="mono_right">Mono – Right channel</option>
              <option value="mono_mix">Mono – Mix L+R</option>
            </select></div>
          <div><label class="lbl">Audio Bitrate</label><input id="s-abitrate" class="inp" type="text" value="256k"></div>
          <div><label class="lbl">Audio Tracks
              <span class="info-tip" data-tip="Mixdown outputs one normalized track taken from your Mix Track below — best for upload. Mix + stems also keeps every other OBS track (mic, desktop, game…) as raw, sample-aligned stems so you can re-mix in Premiere/Resolve.">i</span>
            </label>
            <select id="s-audio-tracks" class="inp">
              <option value="mixdown">Mixdown – single track</option>
              <option value="stems">Mix + stems (keep all)</option>
            </select></div>
          <div><label class="lbl">Mix Track #
              <span class="info-tip" data-tip="Which OBS audio track is your full mix. It drives silence detection, gets loudness-normalized, and is the default track players use. OBS Track 1 is normally the master mix that already contains every source. 1-based.">i</span>
            </label>
            <input id="s-mix-track" class="inp" type="number" min="1" step="1" value="1"></div>
        </div>
        <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border);">
          <div style="font-size:10px;color:var(--purple2);text-transform:uppercase;letter-spacing:.06em;margin-bottom:8px;">Static + Silence Detection</div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
            <div>
              <label class="lbl">Silence Threshold (dB)
                <span class="info-tip" data-tip="Audio level below which the track is considered silent. –45 dB catches very quiet gaps. Raise toward –30 dB if soft music or ambient noise is being incorrectly cut.">i</span>
              </label>
              <input id="s-sil-threshold" class="inp" type="text" value="-45">
            </div>
            <div>
              <label class="lbl">Silence Min Duration (s)
                <span class="info-tip" data-tip="A quiet stretch must last at least this many seconds before it is removed. Shorter values trim brief pauses; longer values only cut extended dead air.">i</span>
              </label>
              <input id="s-sil-duration" class="inp" type="text" value="1.0">
            </div>
            <div>
              <label class="lbl">Freeze Min Duration (s)
                <span class="info-tip" data-tip="Frozen or static video must persist for at least this many seconds before it is removed.">i</span>
              </label>
              <input id="s-freeze-duration" class="inp" type="text" value="1.0">
            </div>
            <div>
              <label class="lbl">Buffer / Padding (s)
                <span class="info-tip" data-tip="Extra seconds kept on each side of every cut point. Prevents hard edits mid-word or mid-action. Increase if cuts feel too abrupt.">i</span>
              </label>
              <input id="s-buffer" class="inp" type="text" value="0.5">
            </div>
            <div>
              <label class="lbl">Ignore Region (X:Y:W:H)
                <span class="info-tip" data-tip="Area blacked out before freeze detection — use for a webcam or HUD overlay that stays still during gameplay. Use the 🎯 button to draw it visually.">i</span>
              </label>
              <div style="display:flex;gap:6px;">
                <input id="s-ignore-region" class="inp" type="text" value="1780:950:300:300" placeholder="blank to disable" style="flex:1;">
                <button id="picker-btn" class="btn-ghost" onclick="openRegionPicker()" title="Draw region on first video frame" style="padding:5px 10px;flex-shrink:0;">🎯</button>
              </div>
            </div>
          </div>
        </div>
        <div style="margin-top:10px;">
          <label class="lbl">Temp Work Directory
            <span class="info-tip" data-tip="Where temporary files are written during processing. Leave blank to use the same folder as the output. Set to a fast drive (e.g. an NVMe SSD) to speed up encoding.">i</span>
          </label>
          <div style="display:flex;gap:6px;">
            <input id="s-work-dir" class="inp" type="text" placeholder="blank = same folder as output" style="flex:1;">
            <button class="btn-ghost" onclick="pickFolder()" style="padding:5px 12px;flex-shrink:0;">Browse…</button>
          </div>
        </div>
        <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border);">
          <button onclick="toggleAdvanced()" style="width:100%;padding:0;background:none;border:none;cursor:pointer;display:flex;align-items:center;gap:8px;color:var(--purple2);">
            <span style="font-size:10px;text-transform:uppercase;letter-spacing:.06em;">Advanced</span>
            <svg id="advanced-arrow" width="12" height="12" fill="none" stroke="currentColor" viewBox="0 0 24 24" style="margin-left:auto;transition:transform .2s;"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7"/></svg>
          </button>
          <div id="advanced-panel" style="display:none;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px;">
            <div><label class="lbl">Output Bitrate
                <span class="info-tip" data-tip="Maximum bitrate of the final YouTube-ready MP4. 10 Mbps is plenty for 1080p. The output is always a clean, NLE-safe H.264 file (BT.709, faststart, regular keyframes).">i</span>
              </label>
              <input id="s-final-bitrate" class="inp" type="text" value="10M"></div>
            <div><label class="lbl">Freeze Sensitivity
                <span class="info-tip" data-tip="How much the image must change frame-to-frame to be considered moving. Lower = stricter. 0.005 catches near-still frames like loading screens. Raise if slow camera movement is being incorrectly cut.">i</span>
              </label>
              <input id="s-freeze-noise" class="inp" type="text" value="0.005"></div>
          </div>
        </div>
        <div id="merge-loud-wrap" style="margin-top:12px;display:none;">
          <label style="display:flex;align-items:center;gap:7px;cursor:pointer;font-size:12px;color:var(--muted);">
            <input id="s-merge-loud" type="checkbox" style="accent-color:var(--purple);width:13px;height:13px;">
            Re-normalize loudness after merging
          </label>
        </div>
      </div>
    </div>

    <!-- Action -->
    <button id="run-btn" class="btn-run" onclick="submitJob()" disabled style="width:100%;">▶ Process Video</button>

    <!-- Jobs -->
    <div class="card" style="padding:16px;">
      <div style="display:flex;align-items:center;margin-bottom:10px;">
        <span class="section-label" style="flex:1;">Jobs</span>
        <span id="jobs-empty" style="font-size:11px;color:var(--dim);">none yet</span>
      </div>
      <div id="jobs-list" style="display:flex;flex-direction:column;gap:8px;"></div>
    </div>
  </div>

  <!-- RIGHT: Log -->
  <div style="display:flex;flex-direction:column;gap:10px;">
    <div style="display:flex;align-items:center;gap:10px;">
      <span class="section-label" style="flex:1;">Log Output <span id="log-jobid" style="color:var(--dim);text-transform:none;"></span></span>
      <label style="display:flex;align-items:center;gap:5px;font-size:11px;color:var(--dim);cursor:pointer;">
        <input id="autoscroll" type="checkbox" checked style="accent-color:var(--purple);">Auto-scroll</label>
      <button class="btn-ghost" onclick="clearLogView()" style="padding:4px 10px;">Clear</button>
    </div>
    <div id="prog-wrap" style="display:none;">
      <div style="display:flex;justify-content:space-between;margin-bottom:5px;">
        <span id="prog-label" style="font-size:11px;color:var(--muted);">Processing…</span>
        <span id="prog-pct" style="font-size:11px;color:var(--purple2);">0%</span>
      </div>
      <div class="prog-track"><div class="prog-fill" id="prog-fill"></div></div>
    </div>
    <div id="log"><span class="l-info">Select files and click "Process Video" to begin.</span></div>
  </div>
</div>

<style>
.lbl{display:flex;align-items:center;gap:4px;font-size:11px;color:var(--dim);margin-bottom:4px;}
.info-tip{display:inline-flex;align-items:center;justify-content:center;width:13px;height:13px;
  border-radius:50%;background:var(--border);color:var(--muted);font-size:8px;font-weight:700;
  cursor:default;flex-shrink:0;user-select:none;}
/* Tooltip is a single shared bubble positioned via JS so it clamps to the viewport
   instead of clipping off the left/top edge near the panel boundary. */
#tip-bubble{position:fixed;top:0;left:0;max-width:250px;background:var(--surf);
  border:1px solid var(--border);color:var(--text);font-size:11px;line-height:1.55;
  padding:8px 11px;border-radius:8px;text-align:left;white-space:normal;opacity:0;
  pointer-events:none;transition:opacity .12s;z-index:1100;font-weight:400;}
</style>

<!-- Region picker modal -->
<div id="region-modal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.85);z-index:1000;align-items:center;justify-content:center;">
  <div style="background:var(--surf);border:1px solid var(--border);border-radius:14px;padding:20px;max-width:90vw;max-height:90vh;display:flex;flex-direction:column;gap:12px;">
    <div style="display:flex;align-items:center;gap:12px;">
      <span style="font-weight:600;font-size:14px;">Draw Ignore Region</span>
      <span style="font-size:11px;color:var(--dim);">Drag to mark the area to exclude from freeze detection (webcam, overlay, etc.)</span>
      <button class="btn-ghost" onclick="closeRegionPicker()" style="margin-left:auto;padding:4px 10px;">✕</button>
    </div>
    <div id="region-loading" style="color:var(--muted);font-size:13px;text-align:center;padding:20px;">Extracting frame…</div>
    <div id="region-frame-wrap" style="display:none;position:relative;cursor:crosshair;user-select:none;line-height:0;">
      <img id="region-img" style="display:block;max-width:80vw;max-height:65vh;" draggable="false">
      <canvas id="region-canvas" style="position:absolute;top:0;left:0;cursor:crosshair;"></canvas>
    </div>
    <div style="display:flex;align-items:center;gap:8px;justify-content:flex-end;">
      <span id="region-coords" style="flex:1;font-size:11px;color:var(--dim);font-family:monospace;"></span>
      <button class="btn-ghost" onclick="closeRegionPicker()">Cancel</button>
      <button class="btn-run" id="region-apply-btn" onclick="applyRegion()" disabled style="flex:none;padding:8px 20px;">Apply</button>
    </div>
  </div>
</div>

<script>
// ── State ───────────────────────────────────────────────────────────────────
let files = [];
let dragSrc = -1;
let mode = 'edit';              // 'edit' | 'merge'
let activeJob = null;           // job id shown in the log panel
const jobs = {};                // id -> {snap, lines:[], es}

// ── File management ──────────────────────────────────────────────────────────
async function pickFiles() {
  const btn = document.getElementById('pick-btn');
  btn.disabled = true; btn.textContent = 'Opening…';
  try {
    const d = await (await fetch('/pick-files', { method:'POST' })).json();
    if (d.error) { appendLog('[!] ' + d.error, 'err'); return; }
    if (d.files) d.files.forEach(f => { if (!files.find(e => e.path === f.path)) files.push(f); });
    renderFiles();
  } catch(e) { appendLog('[!] ' + e, 'err'); }
  finally { btn.disabled = false; btn.textContent = '+ Add Files…'; }
}

function renderFiles() {
  const ul = document.getElementById('file-list');
  const hint = document.getElementById('empty-hint');
  ul.innerHTML = '';
  document.getElementById('run-btn').disabled = files.length === 0;
  hint.style.display = files.length ? 'none' : '';
  files.forEach((f, i) => {
    const li = document.createElement('li');
    li.className = 'file-row'; li.draggable = true;
    li.innerHTML = `
      <span style="color:var(--dim);cursor:grab;user-select:none;" title="Drag to reorder">⠿</span>
      <span style="font-size:11px;font-family:monospace;color:var(--purple2);width:14px;text-align:right;">${i+1}</span>
      <div style="flex:1;min-width:0;">
        <div style="font-size:13px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${f.path}">${f.name}</div>
        <div style="font-size:10px;color:var(--dim);margin-top:1px;">${fmtBytes(f.size)}</div>
      </div>
      <button onclick="removeFile(${i})" style="background:none;border:none;cursor:pointer;color:var(--dim);font-size:17px;line-height:1;padding:0 3px;">×</button>`;
    li.addEventListener('dragstart', () => { dragSrc = i; li.classList.add('dragging'); });
    li.addEventListener('dragend',   () => { li.classList.remove('dragging'); dragSrc = -1; });
    // Only show drag-over highlight and consume the event for internal reorders.
    // External OS file drops (dragSrc === -1) are allowed to bubble up to the card zone.
    li.addEventListener('dragover',  e => { e.preventDefault(); if (dragSrc >= 0) li.classList.add('drag-over'); });
    li.addEventListener('dragleave', () => li.classList.remove('drag-over'));
    li.addEventListener('drop', e => {
      e.preventDefault(); li.classList.remove('drag-over');
      if (dragSrc >= 0 && dragSrc !== i) {
        const m = files.splice(dragSrc, 1)[0]; files.splice(i, 0, m); renderFiles();
        e.stopPropagation(); // internal reorder handled — don't let card zone re-process it
      }
      // External drop (dragSrc === -1): no stopPropagation, bubbles to card handler below
    });
    ul.appendChild(li);
  });
}
function removeFile(i) { files.splice(i, 1); renderFiles(); }

// ── OS file drag-and-drop onto the files card ─────────────────────────────────
// dragCounter handles the enter/leave flicker that occurs when the pointer moves
// between child elements (each child fires its own enter/leave pair).
const VIDEO_EXTS = new Set(['mkv','mp4','mov','avi','webm','m4v','ts','flv']);
const filesCard = document.getElementById('files-card');
let dragCounter = 0;

filesCard.addEventListener('dragenter', e => {
  if (dragSrc >= 0) return;                            // internal row reorder — ignore
  if (!e.dataTransfer.types.includes('Files')) return;
  e.preventDefault();
  if (++dragCounter === 1) filesCard.classList.add('drop-active');
});
filesCard.addEventListener('dragleave', e => {
  if (dragSrc >= 0) return;
  if (--dragCounter <= 0) { dragCounter = 0; filesCard.classList.remove('drop-active'); }
});
filesCard.addEventListener('dragover', e => {
  if (dragSrc >= 0) return;
  if (!e.dataTransfer.types.includes('Files')) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = 'copy';
});
filesCard.addEventListener('drop', e => {
  dragCounter = 0; filesCard.classList.remove('drop-active');
  if (dragSrc >= 0) return;                            // internal reorder already handled
  e.preventDefault();
  // File paths come from the Python-side pywebview drop handler via addDroppedFiles().
  // WebView2 does not expose file.path on File objects; pywebview resolves paths
  // through CoreWebView2File.Path and calls back here once they are known.
});

function addDroppedFiles(newFiles) {
  let added = false;
  for (const f of newFiles) {
    if (!files.find(x => x.path === f.path)) { files.push(f); added = true; }
  }
  if (added) renderFiles();
}

function fmtBytes(n) {
  if (!n) return '—';
  if (n < 1048576) return (n/1024).toFixed(1)+' KB';
  if (n < 1073741824) return (n/1048576).toFixed(1)+' MB';
  return (n/1073741824).toFixed(2)+' GB';
}

// ── Mode ─────────────────────────────────────────────────────────────────────
function setMode(m) {
  mode = m;
  document.getElementById('mode-edit').classList.toggle('on', m === 'edit');
  document.getElementById('mode-merge').classList.toggle('on', m === 'merge');
  document.getElementById('merge-note').style.display = m === 'merge' ? '' : 'none';
  document.getElementById('merge-loud-wrap').style.display = m === 'merge' ? '' : 'none';
  document.getElementById('run-btn').textContent = m === 'merge' ? '▶ Merge Clips' : '▶ Process Video';
}

// ── Tooltips (shared bubble, viewport-clamped) ────────────────────────────────
const tipBubble = document.getElementById('tip-bubble');
function showTip(el) {
  const text = el.getAttribute('data-tip');
  if (!text) return;
  tipBubble.textContent = text;
  tipBubble.style.opacity = '0';           // reset so measurement is clean
  tipBubble.style.left = '0px';
  tipBubble.style.top = '0px';
  const r = el.getBoundingClientRect();
  const m = 8;                             // keep this far from any viewport edge
  const bw = tipBubble.offsetWidth, bh = tipBubble.offsetHeight;
  let left = r.left + r.width / 2 - bw / 2;
  left = Math.max(m, Math.min(left, window.innerWidth - bw - m));
  let top = r.top - bh - 7;                // prefer above the icon
  if (top < m) top = r.bottom + 7;         // flip below when there's no room above
  tipBubble.style.left = left + 'px';
  tipBubble.style.top = top + 'px';
  tipBubble.style.opacity = '1';
}
function hideTip() { tipBubble.style.opacity = '0'; }
document.addEventListener('mouseover', e => {
  const t = e.target.closest('.info-tip');
  if (t) showTip(t);
});
document.addEventListener('mouseout', e => {
  if (e.target.closest('.info-tip')) hideTip();
});

// ── Settings ─────────────────────────────────────────────────────────────────
function toggleSettings() {
  const p = document.getElementById('settings-panel'), a = document.getElementById('settings-arrow');
  const open = p.style.display === 'none';
  p.style.display = open ? '' : 'none';
  a.style.transform = open ? 'rotate(180deg)' : '';
}
function toggleAdvanced() {
  const p = document.getElementById('advanced-panel'), a = document.getElementById('advanced-arrow');
  const open = p.style.display === 'none';
  p.style.display = open ? 'grid' : 'none';
  a.style.transform = open ? 'rotate(180deg)' : '';
}
function getSettings() {
  return {
    FPS: val('s-fps'),
    AUDIO_MODE: val('s-audio-mode'), AUDIO_BITRATE: val('s-abitrate'),
    AUDIO_TRACKS_MODE: val('s-audio-tracks'), MIX_TRACK: val('s-mix-track'),
    FINAL_VIDEO_BITRATE: val('s-final-bitrate'),
    SILENCE_THRESHOLD: val('s-sil-threshold'), SILENCE_DURATION: val('s-sil-duration'),
    FREEZE_NOISE: val('s-freeze-noise'), FREEZE_DURATION: val('s-freeze-duration'),
    BUFFER_SECONDS: val('s-buffer'), IGNORE_REGION: val('s-ignore-region'),
    WORK_PARENT_DIR: val('s-work-dir'),
  };
}
const val = id => document.getElementById(id).value;

// ── Settings persistence ──────────────────────────────────────────────────────
const SETTINGS_FIELDS = {
  FPS: 's-fps', AUDIO_MODE: 's-audio-mode', AUDIO_BITRATE: 's-abitrate',
  AUDIO_TRACKS_MODE: 's-audio-tracks', MIX_TRACK: 's-mix-track',
  FINAL_VIDEO_BITRATE: 's-final-bitrate',
  SILENCE_THRESHOLD: 's-sil-threshold',
  SILENCE_DURATION: 's-sil-duration', FREEZE_NOISE: 's-freeze-noise',
  FREEZE_DURATION: 's-freeze-duration', BUFFER_SECONDS: 's-buffer',
  IGNORE_REGION: 's-ignore-region', WORK_PARENT_DIR: 's-work-dir',
};
async function loadSavedSettings() {
  try {
    const saved = await (await fetch('/settings')).json();
    for (const [key, elId] of Object.entries(SETTINGS_FIELDS)) {
      const v = saved[key];
      if (v !== undefined && v !== null && String(v) !== '') {
        const el = document.getElementById(elId);
        if (el) el.value = String(v);
      }
    }
  } catch(e) {}
}

// ── Folder picker (work dir) ──────────────────────────────────────────────────
async function pickFolder() {
  const d = await (await fetch('/pick-folder', { method:'POST' })).json();
  if (d.path) document.getElementById('s-work-dir').value = d.path;
}

// ── Region picker ─────────────────────────────────────────────────────────────
let regionVideoW = 1920, regionVideoH = 1080;
let regionRect = null, regionDragging = false, regionStart = null;

async function openRegionPicker() {
  if (!files.length) { alert('Add a video file first, then pick the ignore region.'); return; }
  const modal = document.getElementById('region-modal');
  const loading = document.getElementById('region-loading');
  const wrap = document.getElementById('region-frame-wrap');
  modal.style.display = 'flex';
  loading.style.display = '';
  wrap.style.display = 'none';
  regionRect = null;
  document.getElementById('region-apply-btn').disabled = true;
  document.getElementById('region-coords').textContent = '';

  try {
    const resp = await fetch('/frame?path=' + encodeURIComponent(files[0].path));
    if (!resp.ok) {
      let msg = 'Could not extract frame from video.';
      try { const j = await resp.json(); msg += '\\n\\n' + (j.detail || j.error || ''); } catch(e) {}
      alert(msg); closeRegionPicker(); return;
    }
    regionVideoW = parseInt(resp.headers.get('X-Video-Width') || '1920');
    regionVideoH = parseInt(resp.headers.get('X-Video-Height') || '1080');
    const blob = await resp.blob();
    const img = document.getElementById('region-img');
    img.onload = () => {
      const canvas = document.getElementById('region-canvas');
      // Use natural (pixel) dimensions as the drawing surface so coords are
      // always valid regardless of how large the image is displayed on screen.
      canvas.width  = img.naturalWidth;
      canvas.height = img.naturalHeight;
      canvas.style.width  = '100%';
      canvas.style.height = '100%';
      loading.style.display = 'none';
      wrap.style.display = '';
    };
    img.src = URL.createObjectURL(blob);
  } catch(e) { alert('Error: ' + e); closeRegionPicker(); }
}

function closeRegionPicker() {
  document.getElementById('region-modal').style.display = 'none';
}

function applyRegion() {
  if (!regionRect) return;
  const canvas = document.getElementById('region-canvas');
  // regionRect is already in canvas-pixel space (naturalWidth × naturalHeight).
  // Scale to original video dimensions.
  const sx = regionVideoW / canvas.width, sy = regionVideoH / canvas.height;
  const x = Math.round(regionRect.x * sx), y = Math.round(regionRect.y * sy);
  const w = Math.round(regionRect.w * sx), h = Math.round(regionRect.h * sy);
  document.getElementById('s-ignore-region').value = `${x}:${y}:${w}:${h}`;
  closeRegionPicker();
}

(function setupRegionCanvas() {
  const canvas = document.getElementById('region-canvas');
  const ctx = canvas.getContext('2d');

  // Convert any mouse event to canvas pixel coordinates.
  // Clamps to canvas bounds so dragging outside still works,
  // and snaps to the exact edge within the last SNAP_DIST pixels.
  const SNAP_DIST = 30; // canvas pixels — snap zone near each edge
  function pos(e) {
    const r = canvas.getBoundingClientRect();
    let x = (e.clientX - r.left) * canvas.width  / r.width;
    let y = (e.clientY - r.top)  * canvas.height / r.height;
    // Clamp to canvas bounds
    x = Math.max(0, Math.min(canvas.width,  x));
    y = Math.max(0, Math.min(canvas.height, y));
    // Snap to edges
    if (x < SNAP_DIST)                    x = 0;
    if (x > canvas.width  - SNAP_DIST)    x = canvas.width;
    if (y < SNAP_DIST)                    y = 0;
    if (y > canvas.height - SNAP_DIST)    y = canvas.height;
    return { x, y };
  }
  function drawRect(rect) {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = 'rgba(248,113,113,0.18)';
    ctx.fillRect(rect.x, rect.y, rect.w, rect.h);
    ctx.strokeStyle = '#f87171';
    ctx.lineWidth = Math.max(2, canvas.width / 640);
    ctx.strokeRect(rect.x, rect.y, rect.w, rect.h);
  }
  function updateCoords(rect) {
    const sx = regionVideoW / canvas.width, sy = regionVideoH / canvas.height;
    document.getElementById('region-coords').textContent =
      `${Math.round(rect.x*sx)}:${Math.round(rect.y*sy)}:${Math.round(rect.w*sx)}:${Math.round(rect.h*sy)}`;
  }

  canvas.addEventListener('mousedown', e => {
    e.preventDefault();
    regionStart = pos(e); regionDragging = true; regionRect = null;
    document.getElementById('region-apply-btn').disabled = true;
    document.getElementById('region-coords').textContent = '';
  });

  // Track on document so dragging outside the canvas still updates the rect
  document.addEventListener('mousemove', e => {
    if (!regionDragging || !regionStart) return;
    const p = pos(e);
    const rect = { x: Math.min(regionStart.x, p.x), y: Math.min(regionStart.y, p.y),
                   w: Math.abs(p.x - regionStart.x),  h: Math.abs(p.y - regionStart.y) };
    drawRect(rect); regionRect = rect; updateCoords(rect);
  });
  document.addEventListener('mouseup', () => {
    if (!regionDragging) return;
    regionDragging = false;
    if (regionRect && regionRect.w > 5 && regionRect.h > 5)
      document.getElementById('region-apply-btn').disabled = false;
  });
})();

// ── Submit ───────────────────────────────────────────────────────────────────
async function submitJob() {
  if (!files.length) return;
  const body = { files: files.map(f => f.path), settings: getSettings() };
  let url = '/run';
  if (mode === 'merge') {
    url = '/merge';
    body.merge_loudnorm = document.getElementById('s-merge-loud').checked;
  }
  const d = await (await fetch(url, {
    method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)
  })).json();
  if (d.error) { appendLog('[!] ' + d.error, 'err'); return; }
  openJob(d.job_id);
  setActive(d.job_id);
}

// ── Job streaming ────────────────────────────────────────────────────────────
function openJob(id) {
  if (jobs[id] && jobs[id].es) return;
  jobs[id] = jobs[id] || { snap:{id, status:'queued', progress:0, kind:mode}, lines:[] };
  const es = new EventSource('/stream/' + id);
  jobs[id].es = es;
  es.onmessage = e => {
    const m = JSON.parse(e.data);
    const j = jobs[id];
    if (m.type === 'snapshot') { j.snap = m; renderJobs(); }
    else if (m.type === 'log') {
      j.lines.push(m.line);
      if (id === activeJob) appendLog(m.line);
    }
    else if (m.type === 'progress') {
      j.snap.progress = m.progress; j.snap.progress_label = m.label; j.snap.status = m.status;
      if (id === activeJob) setProgress(m.progress, m.label);
      renderJobs();
    }
    else if (m.type === 'done') {
      j.snap.status = m.status; j.snap.output = m.output; j.snap.error = m.error;
      es.close(); j.es = null; renderJobs(); updateQueueBadge();
      if (id === activeJob && m.status === 'done') setProgress(100, 'Complete');
    }
  };
  es.onerror = () => {};
  updateQueueBadge();
}

function setActive(id) {
  activeJob = id;
  const j = jobs[id]; if (!j) return;
  document.getElementById('log-jobid').textContent = '· ' + (j.snap.kind === 'merge' ? 'merge' : 'edit') + ' ' + id.slice(0,6);
  document.getElementById('log').innerHTML = '';
  logSeeded = false;
  j.lines.forEach(l => appendLog(l));
  setProgress(j.snap.progress || 0, j.snap.progress_label || '');
  renderJobs();
}

function renderJobs() {
  const wrap = document.getElementById('jobs-list');
  const ids = Object.keys(jobs);
  document.getElementById('jobs-empty').style.display = ids.length ? 'none' : '';
  wrap.innerHTML = '';
  ids.slice().reverse().forEach(id => {
    const s = jobs[id].snap;
    const row = document.createElement('div');
    row.className = 'job-row' + (id === activeJob ? ' active' : '');
    row.onclick = () => setActive(id);
    const running = s.status === 'running' || s.status === 'queued';
    const label = (s.output_name) || (s.inputs ? s.inputs[0] : id);
    row.innerHTML = `
      <div style="display:flex;align-items:center;gap:8px;">
        <span style="flex:1;font-size:12px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${(s.kind==='merge'?'⬡ ':'✂ ')}${label}</span>
        <span class="badge b-${s.status}">${statusText(s)}</span>
      </div>
      <div class="prog-track" style="margin-top:8px;"><div class="prog-fill" style="width:${s.progress||0}%;"></div></div>
      <div style="display:flex;align-items:center;gap:8px;margin-top:7px;">
        <span style="flex:1;font-size:10px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${s.progress_label||''}</span>
        ${running ? `<button class="btn-ghost btn-danger" style="padding:3px 9px;" onclick="event.stopPropagation();stopJob('${id}')">Stop</button>`
                  : (s.status==='done' ? `<button class="btn-ghost" style="padding:3px 9px;" onclick="event.stopPropagation();revealJob('${id}')">Open in Finder</button>` : '')}
      </div>`;
    wrap.appendChild(row);
  });
}
function statusText(s) {
  if (s.status === 'running') return '<span class="spin">↻</span> ' + (s.progress||0) + '%';
  if (s.status === 'queued') return 'Queued';
  if (s.status === 'done') return '✓ Done';
  if (s.status === 'failed') return '✗ Failed';
  if (s.status === 'cancelled') return '⛔ Stopped';
  return s.status;
}
async function stopJob(id) { await fetch('/stop/' + id, { method:'POST' }); }
async function revealJob(id) {
  const out = jobs[id] && jobs[id].snap.output;
  if (out) await fetch('/reveal', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({path: out}) });
}
function updateQueueBadge() {
  const arr = Object.values(jobs).map(j => j.snap.status);
  const running = arr.filter(s => s === 'running').length;
  const queued = arr.filter(s => s === 'queued').length;
  const b = document.getElementById('queue-badge');
  if (running || queued) { b.className = 'badge b-running'; b.innerHTML = `<span class="spin">↻</span> ${running} running, ${queued} queued`; }
  else { b.className = 'badge b-idle'; b.textContent = '● Idle'; }
}

// ── Log panel ────────────────────────────────────────────────────────────────
const logEl = document.getElementById('log');
let logSeeded = true;
function classify(line) {
  if (/\\[!\\]|Error|ERROR|FAILED|Exception|Traceback/i.test(line)) return 'err';
  if (/Warning|warning/.test(line)) return 'warn';
  if (/#######/.test(line)) return 'step';
  if (/\\[i\\]/.test(line)) return 'info';
  if (/complete|saved as|Done/i.test(line)) return 'ok';
  return 'def';
}
function appendLog(line, cls) {
  if (logSeeded) { logEl.innerHTML = ''; logSeeded = false; }
  const div = document.createElement('div');
  div.className = 'l-' + (cls || classify(line));
  div.textContent = line;
  logEl.appendChild(div);
  if (document.getElementById('autoscroll').checked) logEl.scrollTop = logEl.scrollHeight;
}
function clearLogView() { logEl.innerHTML = '<span class="l-info">Log cleared.</span>'; logSeeded = false; }
function setProgress(pct, label) {
  document.getElementById('prog-wrap').style.display = '';
  document.getElementById('prog-fill').style.width = pct + '%';
  document.getElementById('prog-pct').textContent = pct + '%';
  if (label) document.getElementById('prog-label').textContent = label;
}

// ── Restore jobs + settings on load ──────────────────────────────────────────
async function restore() {
  await loadSavedSettings();
  try {
    const d = await (await fetch('/jobs')).json();
    (d.jobs || []).forEach(s => {
      jobs[s.id] = { snap: s, lines: [], es: null };
      if (s.status === 'running' || s.status === 'queued') openJob(s.id);
    });
    const ids = Object.keys(jobs);
    if (ids.length) setActive(ids[ids.length - 1]);
    renderJobs(); updateQueueBadge();
  } catch(e) {}
}
restore();
</script>
</body>
</html>
"""


# ════════════════════════════════════════════════════════════════════════════
# Entry point
# ════════════════════════════════════════════════════════════════════════════
def _free_port(preferred):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


if __name__ == "__main__":
    import webview

    port = _free_port(DEFAULT_PORT)
    url = f"http://127.0.0.1:{port}"
    print(f"\n{'-'*50}\n  VOD Editor UI\n  URL: {url}\n{'-'*50}\n")

    # Flask must run in a background thread; pywebview owns the main thread.
    flask_ready = threading.Event()

    def run_flask():
        import werkzeug.serving
        _orig_make = werkzeug.serving.make_server

        def _patched(*a, **kw):
            srv = _orig_make(*a, **kw)
            flask_ready.set()
            return srv

        werkzeug.serving.make_server = _patched
        app.run(host="127.0.0.1", port=port, debug=False, threaded=True)

    threading.Thread(target=run_flask, daemon=True).start()
    flask_ready.wait(timeout=10)

    window = webview.create_window("VOD Editor", url, width=1400, height=900,
                                   min_size=(900, 600))

    _VIDEO_EXTS = {'mkv', 'mp4', 'mov', 'avi', 'webm', 'm4v', 'ts', 'flv'}

    def _on_loaded():
        # Register a pywebview DOM drop handler so WebView2 can provide the
        # actual local file paths (via CoreWebView2File.Path / pywebviewFullPath).
        def _handle_drop(e):
            dropped = (e.get('dataTransfer') or {}).get('files') or []
            new_files = []
            for f in dropped:
                path = f.get('pywebviewFullPath', '')
                if not path:
                    continue
                ext = path.rsplit('.', 1)[-1].lower()
                if ext not in _VIDEO_EXTS:
                    continue
                size = os.path.getsize(path) if os.path.isfile(path) else 0
                new_files.append({
                    'name': os.path.basename(path),
                    'path': path,
                    'size': size,
                })
            if new_files:
                window.evaluate_js(f'addDroppedFiles({json.dumps(new_files)})')

        try:
            card = window.dom.get_element('#files-card')
            if card is not None:
                card.on('drop', _handle_drop)
            else:
                print("drag-and-drop: #files-card not found in DOM")
        except Exception as exc:
            print(f"drag-and-drop: failed to register drop handler: {exc!r}")

    try:
        window.events.loaded += _on_loaded
    except Exception:
        pass

    def _on_closing(*_):
        # Start tearing down in-flight encodes the moment the window begins to
        # close, so no ffmpeg child is left holding a lock on the install folder.
        JOBS.shutdown()

    try:
        window.events.closing += _on_closing
    except Exception:
        pass

    webview.start()
    JOBS.shutdown()        # belt-and-suspenders: ensure no ffmpeg survives us
    os._exit(0)
