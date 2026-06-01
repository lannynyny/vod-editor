#!/usr/bin/env python3
"""
VOD Editor UI  —  browser-based wrapper for post.sh
────────────────────────────────────────────────────
Setup:   pip install flask
Run:     python vod_editor_ui.py
         (opens http://127.0.0.1:7890 automatically)
"""

import json
import os
import queue
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

try:
    from flask import Flask, Response, jsonify, request, stream_with_context
except ImportError:
    print("\n  Flask is required.  Install it with:\n\n    pip install flask\n")
    sys.exit(1)

SCRIPT_DIR  = Path(__file__).parent
SCRIPT_PATH = SCRIPT_DIR / "post.sh"
PORT        = 7890

# ── Global process state ──────────────────────────────────────────────────────
_lock    = threading.Lock()
_proc    = None
_running = False
_log_q: queue.Queue = queue.Queue()

app = Flask(__name__)

# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return HTML, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/pick-files", methods=["POST"])
def pick_files():
    """Open a native macOS file dialog and return selected file paths."""
    result = subprocess.run(
        [
            "osascript",
            "-e", 'set result_text to ""',
            "-e", 'set file_list to choose file with prompt "Select video files to process" with multiple selections allowed',
            "-e", "repeat with f in file_list",
            "-e", "  set result_text to result_text & (POSIX path of f) & linefeed",
            "-e", "end repeat",
            "-e", "return result_text",
        ],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        err = result.stderr.strip()
        if "-128" in err or "User canceled" in err:
            return jsonify({"files": [], "cancelled": True})
        return jsonify({"error": err}), 500

    paths = [p.strip() for p in result.stdout.strip().splitlines() if p.strip()]
    files = [
        {
            "name": Path(p).name,
            "path": p,
            "size": os.path.getsize(p) if os.path.isfile(p) else 0,
        }
        for p in paths
    ]
    return jsonify({"files": files})


@app.route("/run", methods=["POST"])
def run_script():
    global _proc, _running, _log_q

    with _lock:
        if _running:
            return jsonify({"error": "Already running"}), 409

    data       = request.get_json(force=True)
    file_paths = data.get("files", [])
    settings   = data.get("settings", {})
    caffeinate = data.get("caffeinate", True)

    if not file_paths:
        return jsonify({"error": "No files provided"}), 400
    for fp in file_paths:
        if not os.path.isfile(fp):
            return jsonify({"error": f"File not found: {fp}"}), 400
    if not SCRIPT_PATH.exists():
        return jsonify({"error": f"post.sh not found at {SCRIPT_PATH}"}), 500

    env = os.environ.copy()
    for key in (
        "FPS", "INTERMEDIATE_VIDEO_BITRATE", "AUDIO_MODE", "AUDIO_BITRATE",
        "FINAL_VIDEO_MODE", "MULTI_INPUT_MODE", "WORK_PARENT_DIR",
        "AE_PROGRESS_MODE", "INTERMEDIATE_AUDIO_CODEC",
        "EDIT_MODE", "SILENCE_THRESHOLD", "SILENCE_DURATION",
        "FREEZE_NOISE", "FREEZE_DURATION", "BUFFER_SECONDS", "IGNORE_REGION",
    ):
        val = settings.get(key, "").strip()
        if val:
            env[key] = val

    cwd = str(Path(file_paths[0]).parent)
    cmd = ["bash", str(SCRIPT_PATH)] + file_paths
    if caffeinate:
        cmd = ["caffeinate"] + cmd

    with _lock:
        _running = True
        _log_q   = queue.Queue()

    def worker():
        global _proc, _running
        rc = -1
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                env=env,
                text=True,
                bufsize=1,
            )
            with _lock:
                _proc = proc
            for line in proc.stdout:
                _log_q.put({"line": line.rstrip()})
            proc.wait()
            rc = proc.returncode
        except Exception as exc:
            _log_q.put({"line": f"[!] Exception: {exc}"})
        finally:
            with _lock:
                _running = False
                _proc    = None
            _log_q.put({"done": True, "rc": rc})

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/stream")
def stream():
    def generate():
        while True:
            try:
                msg = _log_q.get(timeout=30)
                yield f"data: {json.dumps(msg)}\n\n"
                if msg.get("done"):
                    break
            except queue.Empty:
                yield 'data: {"heartbeat":true}\n\n'

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/stop", methods=["POST"])
def stop():
    with _lock:
        proc = _proc
    if proc:
        try:
            proc.terminate()
        except Exception:
            pass
    return jsonify({"ok": True})


@app.route("/reveal", methods=["POST"])
def reveal():
    path = (request.get_json(force=True) or {}).get("path", "")
    if path and os.path.exists(path):
        subprocess.run(["open", "-R", path], check=False)
    return jsonify({"ok": True})


# ── HTML ──────────────────────────────────────────────────────────────────────

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>VOD Editor</title>
<script src="https://cdn.tailwindcss.com"></script>
<style>
:root {
  --bg:      #0a0a14;
  --surf:    #111122;
  --surf2:   #191930;
  --border:  #252548;
  --purple:  #7c3aed;
  --purple2: #a78bfa;
  --gold:    #c9a227;
  --cyan:    #22d3ee;
  --green:   #10b981;
  --red:     #f87171;
  --text:    #e2e8f0;
  --muted:   #94a3b8;
  --dim:     #475569;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; min-height: 100vh; }
::-webkit-scrollbar { width: 5px; height: 5px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: var(--border); border-radius: 3px; }

.card  { background: var(--surf);  border: 1px solid var(--border); border-radius: 14px; }
.card2 { background: var(--surf2); border: 1px solid var(--border); border-radius: 10px; }

.inp {
  width: 100%; background: var(--surf2); border: 1px solid var(--border);
  border-radius: 8px; padding: 7px 11px; font-size: 13px; color: var(--text);
  outline: none; transition: border-color .15s;
}
.inp:focus { border-color: var(--purple); }
select.inp { cursor: pointer; }

.btn-run {
  background: var(--purple); color: #fff; border: none;
  border-radius: 10px; padding: 12px 20px; font-size: 14px; font-weight: 600;
  cursor: pointer; transition: background .15s, transform .08s; flex: 1;
}
.btn-run:hover:not(:disabled) { background: #6d28d9; }
.btn-run:active:not(:disabled) { transform: scale(.97); }
.btn-run:disabled { background: var(--surf2); color: var(--dim); cursor: not-allowed; }

.btn-stop {
  background: #3b0e0e; color: var(--red); border: 1px solid #7f1d1d;
  border-radius: 10px; padding: 12px 20px; font-size: 14px; font-weight: 600;
  cursor: pointer; transition: background .15s; display: none;
}
.btn-stop:hover { background: #5c1010; }

.btn-ghost {
  background: transparent; color: var(--muted); border: 1px solid var(--border);
  border-radius: 8px; padding: 5px 12px; font-size: 12px; cursor: pointer;
  transition: color .15s, border-color .15s;
}
.btn-ghost:hover { color: var(--text); border-color: var(--purple2); }
.btn-ghost:disabled { opacity: .4; cursor: not-allowed; }

/* File rows */
.file-row {
  background: var(--surf2); border: 1px solid var(--border); border-radius: 9px;
  padding: 9px 12px; display: flex; align-items: center; gap: 10px;
  transition: border-color .12s;
}
.file-row:hover    { border-color: var(--purple2); }
.file-row.drag-over { border-color: var(--purple); background: #1a1042; }
.file-row.dragging  { opacity: .4; }

/* Log */
#log {
  font-family: "SF Mono", "Menlo", "Fira Code", monospace;
  font-size: 11.5px; line-height: 1.65;
  background: #050510; border: 1px solid var(--border);
  border-radius: 12px; padding: 14px 16px;
  overflow-y: auto; height: 580px;
}
.l-step  { color: var(--purple2); font-weight: 600; }
.l-info  { color: var(--muted); }
.l-warn  { color: var(--gold); }
.l-err   { color: var(--red); }
.l-prog  { color: var(--cyan); }
.l-ok    { color: var(--green); }
.l-def   { color: #7a859a; }

/* Progress */
.prog-track { height: 4px; background: var(--border); border-radius: 2px; overflow: hidden; }
.prog-fill  { height: 100%; background: var(--purple); border-radius: 2px; width: 0; transition: width .5s ease; }

/* Status badge */
.badge { display: inline-flex; align-items: center; gap: 5px; padding: 4px 10px; border-radius: 20px; font-size: 11px; font-weight: 500; }
.b-idle    { background: var(--surf2); color: var(--dim); border: 1px solid var(--border); }
.b-running { background: #180a36; color: var(--purple2); border: 1px solid var(--purple); }
.b-ok      { background: #031a0e; color: var(--green); border: 1px solid #065f46; }
.b-err     { background: #200808; color: var(--red); border: 1px solid #7f1d1d; }
.b-stop    { background: var(--surf2); color: var(--muted); border: 1px solid var(--border); }

@keyframes spin { to { transform: rotate(360deg); } }
.spin { display: inline-block; animation: spin 1s linear infinite; }

/* Layout */
.layout { max-width: 1140px; margin: 0 auto; padding: 20px 22px; display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
@media (max-width: 780px) { .layout { grid-template-columns: 1fr; } }

.section-label {
  font-size: 11px; font-weight: 600; color: var(--dim);
  text-transform: uppercase; letter-spacing: .07em;
}
</style>
</head>
<body>

<!-- Header -->
<header style="border-bottom:1px solid var(--border);background:#07070f;padding:13px 22px;">
  <div style="max-width:1140px;margin:auto;display:flex;align-items:center;gap:12px;">
    <div style="width:32px;height:32px;border-radius:9px;background:linear-gradient(135deg,#7c3aed,#4338ca);display:flex;align-items:center;justify-content:center;font-size:15px;flex-shrink:0;">▶</div>
    <div>
      <div style="font-weight:700;font-size:15px;">VOD Editor</div>
      <div style="font-size:11px;color:var(--dim);">MTGO Video Processor for YouTube</div>
    </div>
    <div style="margin-left:auto;">
      <span id="status-badge" class="badge b-idle">● Idle</span>
    </div>
  </div>
</header>

<div class="layout">

  <!-- ── LEFT PANEL ──────────────────────────────────────────────────── -->
  <div style="display:flex;flex-direction:column;gap:16px;">

    <!-- File picker -->
    <div class="card" style="padding:16px;">
      <div style="display:flex;align-items:center;margin-bottom:14px;">
        <span class="section-label" style="flex:1;">Input Files</span>
        <button id="pick-btn" class="btn-ghost" onclick="pickFiles()">+ Add Files…</button>
      </div>

      <ul id="file-list" style="list-style:none;display:flex;flex-direction:column;gap:8px;"></ul>

      <div id="empty-hint" style="text-align:center;padding:24px 0;color:var(--dim);font-size:13px;">
        <div style="font-size:26px;margin-bottom:7px;opacity:.5;">🎬</div>
        <div>No files selected</div>
        <div style="font-size:11px;margin-top:3px;">Click "+ Add Files…" to open a file picker</div>
      </div>
    </div>

    <!-- Settings -->
    <div class="card" style="overflow:hidden;">
      <button onclick="toggleSettings()" style="width:100%;padding:13px 16px;background:none;border:none;border-bottom:0;cursor:pointer;display:flex;align-items:center;gap:8px;color:var(--muted);">
        <svg width="13" height="13" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z"/><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z"/></svg>
        <span class="section-label">Settings</span>
        <svg id="settings-arrow" width="13" height="13" fill="none" stroke="currentColor" viewBox="0 0 24 24" style="margin-left:auto;transition:transform .2s;"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7"/></svg>
      </button>

      <div id="settings-panel" style="display:none;padding:0 16px 16px;border-top:1px solid var(--border);">
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:14px;">

          <div>
            <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">FPS</label>
            <input id="s-fps" class="inp" type="number" value="30" min="24" max="120">
          </div>
          <div>
            <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Video Bitrate</label>
            <input id="s-vbitrate" class="inp" type="text" value="18M" placeholder="e.g. 18M">
          </div>

          <div>
            <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Audio Mode</label>
            <select id="s-audio-mode" class="inp">
              <option value="stereo">Stereo</option>
              <option value="mono_left">Mono – Left channel</option>
              <option value="mono_right">Mono – Right channel</option>
              <option value="mono_mix">Mono – Mix L+R</option>
            </select>
          </div>
          <div>
            <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Audio Bitrate</label>
            <input id="s-abitrate" class="inp" type="text" value="256k">
          </div>

          <div>
            <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Final Video Mode</label>
            <select id="s-final-mode" class="inp">
              <option value="copy">Copy (fast)</option>
              <option value="reencode">Re-encode (slow)</option>
            </select>
          </div>
          <div>
            <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Multi-Input Mode</label>
            <select id="s-multi-mode" class="inp">
              <option value="split">Split (faster)</option>
              <option value="combined">Combined (legacy)</option>
            </select>
          </div>

          <div>
            <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Intermediate Audio</label>
            <select id="s-int-audio" class="inp">
              <option value="flac">FLAC (lossless)</option>
              <option value="aac">AAC (faster)</option>
            </select>
          </div>
          <div>
            <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Progress Mode</label>
            <select id="s-progress" class="inp">
              <option value="heartbeat">Heartbeat</option>
              <option value="percent">Percent (verbose)</option>
              <option value="off">Off</option>
            </select>
          </div>

        </div>

        <!-- Static+silence detection settings -->
        <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border);">
          <div style="font-size:10px;color:var(--purple2);text-transform:uppercase;letter-spacing:.06em;margin-bottom:8px;">Static + Silence Detection</div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
            <div>
              <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Edit Mode</label>
              <select id="s-edit-mode" class="inp">
                <option value="static_silence">Static + Silence (new)</option>
                <option value="silence_only">Silence Only (legacy)</option>
              </select>
            </div>
            <div>
              <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Silence Threshold (dB)</label>
              <input id="s-sil-threshold" class="inp" type="text" value="-45" placeholder="-45">
            </div>
            <div>
              <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Silence Min Duration (s)</label>
              <input id="s-sil-duration" class="inp" type="text" value="1.5" placeholder="1.5">
            </div>
            <div>
              <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Freeze Sensitivity</label>
              <input id="s-freeze-noise" class="inp" type="text" value="0.001" placeholder="0.001">
            </div>
            <div>
              <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Freeze Min Duration (s)</label>
              <input id="s-freeze-duration" class="inp" type="text" value="1.5" placeholder="1.5">
            </div>
            <div>
              <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Buffer / Padding (s)</label>
              <input id="s-buffer" class="inp" type="text" value="0.5" placeholder="0.5">
            </div>
          </div>
          <div style="margin-top:8px;">
            <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Ignore Region <span style="font-weight:400;">(X:Y:W:H — leave blank to disable)</span></label>
            <input id="s-ignore-region" class="inp" type="text" placeholder="e.g. 1720:880:200:200 for bottom-right webcam">
          </div>
        </div>

        <div style="margin-top:10px;">
          <label style="display:block;font-size:11px;color:var(--dim);margin-bottom:4px;">Temp Work Directory <span style="font-weight:400;">(leave blank = auto)</span></label>
          <input id="s-work-dir" class="inp" type="text" placeholder="/Volumes/FastDrive (optional)">
        </div>

        <div style="margin-top:12px;">
          <label style="display:flex;align-items:center;gap:7px;cursor:pointer;font-size:12px;color:var(--muted);">
            <input id="s-caffeinate" type="checkbox" checked style="accent-color:var(--purple);width:13px;height:13px;">
            Use <code style="font-size:11px;background:var(--surf2);padding:1px 5px;border-radius:4px;">caffeinate</code> — prevent sleep during processing
          </label>
        </div>
      </div>
    </div>

    <!-- Progress bar -->
    <div id="progress-area" style="display:none;">
      <div style="display:flex;justify-content:space-between;margin-bottom:5px;">
        <span id="prog-label" style="font-size:11px;color:var(--muted);">Processing…</span>
        <span id="prog-pct" style="font-size:11px;color:var(--purple2);">0%</span>
      </div>
      <div class="prog-track"><div class="prog-fill" id="prog-fill"></div></div>
    </div>

    <!-- Action buttons -->
    <div style="display:flex;gap:10px;">
      <button id="run-btn" class="btn-run" onclick="runProcess()" disabled>▶ Process Video</button>
      <button id="stop-btn" class="btn-stop" onclick="stopProcess()">■ Stop</button>
    </div>

    <!-- Output reveal -->
    <div id="output-card" class="card2" style="display:none;padding:11px 14px;display:none;">
      <div style="display:flex;align-items:center;gap:10px;">
        <span style="color:var(--green);font-size:18px;flex-shrink:0;">✓</span>
        <div style="flex:1;min-width:0;">
          <div style="font-size:11px;color:var(--muted);margin-bottom:2px;">Output saved</div>
          <div id="output-path" style="font-size:11px;color:var(--text);font-family:monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></div>
        </div>
        <button class="btn-ghost" onclick="revealOutput()" style="white-space:nowrap;flex-shrink:0;">Open in Finder</button>
      </div>
    </div>

  </div>

  <!-- ── RIGHT PANEL: Log ──────────────────────────────────────────── -->
  <div style="display:flex;flex-direction:column;gap:10px;">
    <div style="display:flex;align-items:center;gap:10px;">
      <span class="section-label" style="flex:1;">Log Output</span>
      <label style="display:flex;align-items:center;gap:5px;font-size:11px;color:var(--dim);cursor:pointer;">
        <input id="autoscroll" type="checkbox" checked style="accent-color:var(--purple);">Auto-scroll
      </label>
      <button class="btn-ghost" onclick="clearLog()" style="padding:4px 10px;">Clear</button>
    </div>
    <div id="log"><span class="l-info">Select files and click "Process Video" to begin.</span></div>
  </div>

</div>

<script>
// ── State ──────────────────────────────────────────────────────────────────
let files   = [];
let dragSrc = -1;
let evtSrc  = null;
let outputPath = null;
let lastPct = 0;

// ── File management ────────────────────────────────────────────────────────
async function pickFiles() {
  const btn = document.getElementById('pick-btn');
  btn.disabled = true;
  btn.textContent = 'Opening…';
  try {
    const r = await fetch('/pick-files', { method: 'POST' });
    const d = await r.json();
    if (d.error) { logLine('[!] ' + d.error, 'err'); return; }
    if (d.files && d.files.length) {
      d.files.forEach(f => {
        if (!files.find(e => e.path === f.path)) files.push(f);
      });
      renderFiles();
    }
  } catch(e) { logLine('[!] ' + e, 'err'); }
  finally { btn.disabled = false; btn.textContent = '+ Add Files…'; }
}

function renderFiles() {
  const ul    = document.getElementById('file-list');
  const hint  = document.getElementById('empty-hint');
  const runBtn = document.getElementById('run-btn');
  ul.innerHTML = '';
  if (!files.length) {
    hint.style.display = '';
    runBtn.disabled = true;
    return;
  }
  hint.style.display = 'none';
  runBtn.disabled = false;

  files.forEach((f, i) => {
    const li = document.createElement('li');
    li.className = 'file-row';
    li.draggable = true;
    li.dataset.idx = i;
    li.innerHTML = `
      <span style="color:var(--dim);cursor:grab;user-select:none;font-size:13px;" title="Drag to reorder">⠿</span>
      <span style="font-size:11px;font-family:monospace;color:var(--purple2);width:14px;text-align:right;flex-shrink:0;">${i+1}</span>
      <div style="flex:1;min-width:0;">
        <div style="font-size:13px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${f.path}">${f.name}</div>
        <div style="font-size:10px;color:var(--dim);margin-top:1px;">${fmtBytes(f.size)}</div>
      </div>
      <button onclick="removeFile(${i})" style="background:none;border:none;cursor:pointer;color:var(--dim);font-size:17px;line-height:1;padding:0 3px;transition:color .12s;"
              onmouseover="this.style.color='var(--red)'" onmouseout="this.style.color='var(--dim)'">×</button>
    `;
    li.addEventListener('dragstart', e => { dragSrc = i; li.classList.add('dragging'); e.dataTransfer.effectAllowed = 'move'; });
    li.addEventListener('dragend',   () => { li.classList.remove('dragging'); dragSrc = -1; });
    li.addEventListener('dragover',  e => { e.preventDefault(); li.classList.add('drag-over'); });
    li.addEventListener('dragleave', () => li.classList.remove('drag-over'));
    li.addEventListener('drop', e => {
      e.preventDefault(); li.classList.remove('drag-over');
      if (dragSrc < 0 || dragSrc === i) return;
      const moved = files.splice(dragSrc, 1)[0];
      files.splice(i, 0, moved);
      renderFiles();
    });
    ul.appendChild(li);
  });
}

function removeFile(i) { files.splice(i, 1); renderFiles(); }

function fmtBytes(n) {
  if (!n) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n/1024).toFixed(1) + ' KB';
  if (n < 1073741824) return (n/1048576).toFixed(1) + ' MB';
  return (n/1073741824).toFixed(2) + ' GB';
}

// ── Settings toggle ────────────────────────────────────────────────────────
function toggleSettings() {
  const p = document.getElementById('settings-panel');
  const a = document.getElementById('settings-arrow');
  const open = p.style.display === 'none';
  p.style.display = open ? '' : 'none';
  a.style.transform = open ? 'rotate(180deg)' : '';
}

function getSettings() {
  return {
    FPS:                        document.getElementById('s-fps').value,
    INTERMEDIATE_VIDEO_BITRATE: document.getElementById('s-vbitrate').value,
    AUDIO_MODE:                 document.getElementById('s-audio-mode').value,
    AUDIO_BITRATE:              document.getElementById('s-abitrate').value,
    FINAL_VIDEO_MODE:           document.getElementById('s-final-mode').value,
    MULTI_INPUT_MODE:           document.getElementById('s-multi-mode').value,
    INTERMEDIATE_AUDIO_CODEC:   document.getElementById('s-int-audio').value,
    AE_PROGRESS_MODE:           document.getElementById('s-progress').value,
    WORK_PARENT_DIR:            document.getElementById('s-work-dir').value,
    EDIT_MODE:                  document.getElementById('s-edit-mode').value,
    SILENCE_THRESHOLD:          document.getElementById('s-sil-threshold').value,
    SILENCE_DURATION:           document.getElementById('s-sil-duration').value,
    FREEZE_NOISE:               document.getElementById('s-freeze-noise').value,
    FREEZE_DURATION:            document.getElementById('s-freeze-duration').value,
    BUFFER_SECONDS:             document.getElementById('s-buffer').value,
    IGNORE_REGION:              document.getElementById('s-ignore-region').value,
  };
}

// ── Log ────────────────────────────────────────────────────────────────────
const logEl = document.getElementById('log');
let logSeeded = true;

function classifyLine(line) {
  if (!line) return null;
  if (/\\[!\\]|Error|ERROR|error:|FAILED|Exception|Traceback/i.test(line)) return 'err';
  if (/Warning|warning/.test(line)) return 'warn';
  if (/PROGRESS|\\d+%/.test(line)) return 'prog';
  if (/#######|STEP\\d|Step \\d/i.test(line)) return 'step';
  if (/\\[i\\]|Using |Temp |Locked |Multi|Audio|Final|Intermediate|System context|==/.test(line)) return 'info';
  if (/complete|saved as|success/i.test(line)) return 'ok';
  if (/HEARTBEAT/.test(line)) return null;
  return 'def';
}

function logLine(line, cls) {
  const type = cls || classifyLine(line);
  if (type === null) return;
  if (logSeeded) { logEl.innerHTML = ''; logSeeded = false; }

  const div = document.createElement('div');
  div.className = type ? 'l-' + type : 'l-def';
  div.style.lineHeight = '1.65';
  div.textContent = line;
  logEl.appendChild(div);

  if (document.getElementById('autoscroll').checked)
    logEl.scrollTop = logEl.scrollHeight;

  const m = line.match(/Final file saved as:\\s*(.+)/);
  if (m) { outputPath = m[1].trim(); showOutput(outputPath); }
}

function clearLog() { logEl.innerHTML = '<span class="l-info">Log cleared.</span>'; logSeeded = false; }

// ── Progress ───────────────────────────────────────────────────────────────
function setProgress(pct, label) {
  document.getElementById('progress-area').style.display = '';
  document.getElementById('prog-fill').style.width = pct + '%';
  document.getElementById('prog-pct').textContent = pct + '%';
  if (label) document.getElementById('prog-label').textContent = label;
  lastPct = pct;
}

function parseProgress(line) {
  const m = line.match(/PROGRESS\\s+(\\d+)%(?:\\s+\\(([^)]+)\\))?/);
  if (m) { setProgress(Math.min(100, parseInt(m[1])), m[2] ? 'Step 4: ' + m[2] : 'Processing…'); }
  if (/STEP2:detect_cut/.test(line))  setProgress(lastPct, 'Step 2: Static+silence detection…');
  if (/STEP2:auto-editor/.test(line)) setProgress(lastPct, 'Step 2: Auto-editing…');
  if (/STEP2\\.5:concat/.test(line))  setProgress(lastPct, 'Step 2.5: Concatenating…');
  if (/Step 3/.test(line))            setProgress(lastPct, 'Step 3: Measuring loudness…');
  if (/Step 4/.test(line))            setProgress(lastPct, 'Step 4: Final output…');
}

// ── Status ────────────────────────────────────────────────────────────────
function setStatus(text, cls) {
  const b = document.getElementById('status-badge');
  b.className = 'badge b-' + cls;
  b.innerHTML = text;
}

// ── Run / Stop ────────────────────────────────────────────────────────────
async function runProcess() {
  if (!files.length) return;
  outputPath = null;
  document.getElementById('output-card').style.display = 'none';

  const r = await fetch('/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ files: files.map(f => f.path), settings: getSettings(), caffeinate: document.getElementById('s-caffeinate').checked }),
  });
  const d = await r.json();
  if (d.error) { logLine('[!] ' + d.error, 'err'); return; }

  document.getElementById('run-btn').style.display  = 'none';
  document.getElementById('stop-btn').style.display = '';
  logEl.innerHTML = ''; logSeeded = false;
  setStatus('<span class="spin">↻</span> Processing…', 'running');
  setProgress(0, 'Starting…');
  lastPct = 0;

  if (evtSrc) evtSrc.close();
  evtSrc = new EventSource('/stream');
  evtSrc.onmessage = e => {
    const msg = JSON.parse(e.data);
    if (msg.heartbeat) return;
    if (msg.line !== undefined) { logLine(msg.line); parseProgress(msg.line); }
    if (msg.done) {
      evtSrc.close(); evtSrc = null;
      document.getElementById('run-btn').style.display  = '';
      document.getElementById('stop-btn').style.display = 'none';
      if (msg.rc === 0) { setProgress(100, 'Complete!'); setStatus('✓ Done', 'ok'); }
      else              { setStatus('✗ Failed (rc=' + msg.rc + ')', 'err'); }
    }
  };
  evtSrc.onerror = () => {
    if (!evtSrc || evtSrc.readyState === EventSource.CLOSED) return;
    evtSrc.close(); evtSrc = null;
    document.getElementById('run-btn').style.display  = '';
    document.getElementById('stop-btn').style.display = 'none';
    setStatus('✗ Connection lost', 'err');
  };
}

async function stopProcess() {
  await fetch('/stop', { method: 'POST' });
  if (evtSrc) { evtSrc.close(); evtSrc = null; }
  document.getElementById('run-btn').style.display  = '';
  document.getElementById('stop-btn').style.display = 'none';
  setStatus('⛔ Stopped', 'stop');
  logLine('[i] Processing stopped by user.', 'info');
}

// ── Output reveal ─────────────────────────────────────────────────────────
function showOutput(path) {
  const card = document.getElementById('output-card');
  card.style.display = '';
  document.getElementById('output-path').textContent = path;
}
async function revealOutput() {
  if (!outputPath) return;
  await fetch('/reveal', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({path: outputPath}) });
}
</script>
</body>
</html>
"""

# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    url = f"http://127.0.0.1:{PORT}"
    print(f"\n{'─'*50}")
    print(f"  VOD Editor UI")
    print(f"  URL:    {url}")
    print(f"  Script: {SCRIPT_PATH}")
    if not SCRIPT_PATH.exists():
        print(f"\n  WARNING: post.sh not found at {SCRIPT_PATH}")
    print(f"{'─'*50}\n")
    threading.Thread(
        target=lambda: (__import__("time").sleep(0.8), webbrowser.open(url)),
        daemon=True,
    ).start()
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
