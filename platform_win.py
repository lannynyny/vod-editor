#!/usr/bin/env python3
"""
platform_win.py — OS glue for the VOD Editor.

The shipping target is Windows; each function uses the native Windows mechanism there
(PowerShell file dialog, Explorer reveal, SetThreadExecutionState, taskkill). A small
fallback for macOS/Linux is kept so the app can be developed and tested off-Windows.
"""

import os
import signal
import subprocess
import sys

_IS_WIN = os.name == "nt"
_IS_MAC = sys.platform == "darwin"
_NO_WINDOW = 0x08000000 if _IS_WIN else 0  # subprocess.CREATE_NO_WINDOW

_VIDEO_EXTS = ("mkv", "mp4", "mov", "avi", "webm", "m4v", "ts", "flv")


# ────────────────────────────────────────────────────────────────────────────
# Native "open files" dialog
# ────────────────────────────────────────────────────────────────────────────
_PS_DIALOG = (
    "Add-Type -AssemblyName System.Windows.Forms | Out-Null;"
    "$d = New-Object System.Windows.Forms.OpenFileDialog;"
    "$d.Multiselect = $true;"
    "$d.Title = 'Select video files to process';"
    "$d.Filter = 'Video files|*.mkv;*.mp4;*.mov;*.avi;*.webm;*.m4v;*.ts;*.flv|All files|*.*';"
    "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) "
    "{ $d.FileNames -join [Environment]::NewLine }"
)

_OSA_DIALOG = [
    "osascript",
    "-e", 'set result_text to ""',
    "-e", 'set file_list to choose file with prompt "Select video files to process" with multiple selections allowed',
    "-e", "repeat with f in file_list",
    "-e", "  set result_text to result_text & (POSIX path of f) & linefeed",
    "-e", "end repeat",
    "-e", "return result_text",
]


_PS_FOLDER_DIALOG = (
    "Add-Type -AssemblyName System.Windows.Forms | Out-Null;"
    "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
    "$d.Description = 'Select scratch / temp directory';"
    "$d.ShowNewFolderButton = $true;"
    "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK)"
    "{ Write-Output $d.SelectedPath }"
)


def pick_folder() -> dict:
    """Show a native folder picker. Returns {"path": str} or {"cancelled": True}."""
    if _IS_WIN:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", _PS_FOLDER_DIALOG],
            capture_output=True, text=True, timeout=300, creationflags=_NO_WINDOW,
        )
        path = proc.stdout.strip()
        return {"path": path} if path else {"cancelled": True}
    return {"error": "Folder dialog only available on Windows."}


def pick_files() -> dict:
    """
    Show a native multi-select file dialog. Returns
    {"files": [{"name","path","size"}, ...]} or {"cancelled": True} / {"error": str}.
    """
    if _IS_WIN:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", _PS_DIALOG],
            capture_output=True, text=True, timeout=300, creationflags=_NO_WINDOW,
        )
    elif _IS_MAC:
        proc = subprocess.run(_OSA_DIALOG, capture_output=True, text=True, timeout=300)
        if proc.returncode != 0 and ("-128" in proc.stderr or "User canceled" in proc.stderr):
            return {"cancelled": True}
    else:
        return {"error": "Native file dialog is only available on Windows/macOS. "
                         "Drag files onto the window instead."}

    if proc.returncode != 0:
        return {"error": proc.stderr.strip() or "File dialog failed"}

    paths = [p.strip() for p in proc.stdout.splitlines() if p.strip()]
    if not paths:
        return {"cancelled": True}
    files = [
        {"name": os.path.basename(p), "path": p,
         "size": os.path.getsize(p) if os.path.isfile(p) else 0}
        for p in paths
    ]
    return {"files": files}


# ────────────────────────────────────────────────────────────────────────────
# Reveal a file in the system file browser
# ────────────────────────────────────────────────────────────────────────────
def reveal(path: str) -> None:
    if not path or not os.path.exists(path):
        return
    try:
        if _IS_WIN:
            subprocess.run(["explorer", "/select,", os.path.normpath(path)], check=False)
        elif _IS_MAC:
            subprocess.run(["open", "-R", path], check=False)
        else:
            subprocess.run(["xdg-open", os.path.dirname(path) or "."], check=False)
    except Exception:
        pass


# ────────────────────────────────────────────────────────────────────────────
# Kill a process tree (so a cancelled job leaves no orphan ffmpeg)
# ────────────────────────────────────────────────────────────────────────────
def kill_proc_tree(proc) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        if _IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=_NO_WINDOW)
        else:
            # spawned with start_new_session=True -> proc is its own group leader
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                return
            try:
                proc.wait(timeout=5)
            except Exception:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# ────────────────────────────────────────────────────────────────────────────
# Prevent the machine from sleeping during a job
# ────────────────────────────────────────────────────────────────────────────
class PreventSleep:
    """Context manager: keep the system (and on Windows the request) awake during work."""

    # Windows SetThreadExecutionState flags
    _ES_CONTINUOUS = 0x80000000
    _ES_SYSTEM_REQUIRED = 0x00000001

    def __enter__(self):
        self._caffeinate = None
        if _IS_WIN:
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(
                    self._ES_CONTINUOUS | self._ES_SYSTEM_REQUIRED)
            except Exception:
                pass
        elif _IS_MAC:
            try:
                self._caffeinate = subprocess.Popen(["caffeinate", "-s"])
            except Exception:
                self._caffeinate = None
        return self

    def __exit__(self, *exc):
        if _IS_WIN:
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(self._ES_CONTINUOUS)
            except Exception:
                pass
        elif self._caffeinate is not None:
            try:
                self._caffeinate.terminate()
            except Exception:
                pass
        return False
