# Building the VOD Editor Windows installer

This produces a single `VODEditor-Setup.exe` that a non-technical user can run on a
clean Windows 10/11 machine — no Python, no ffmpeg, no bash required. ffmpeg/ffprobe
are bundled inside the app.

## Do the build on Windows

Use the Parallels Windows 11 VM (or any Windows box). The PyInstaller output and the
bundled ffmpeg are platform-specific, so the build must run on Windows.

### 1. Install the build toolchain (once)

- **Python 3.12 (64-bit)** from python.org — check "Add python.exe to PATH".
  (Avoid 3.14 for the build; PyInstaller hooks lag the newest Python.)
- **Inno Setup 6** from https://jrsoftware.org/isinfo.php

### 2. Set up a build venv (from the repo root)

```powershell
py -3.12 -m venv buildvenv
buildvenv\Scripts\activate
pip install -r requirements.txt -r build\requirements-build.txt
```

### 3. Stage the bundled ffmpeg

```powershell
powershell -ExecutionPolicy Bypass -File build\fetch_ffmpeg.ps1
```

This downloads a static ffmpeg (gyan.dev *release-essentials*, GPL — includes the
`loudnorm`, `freezedetect`, and `silencedetect` filters we use plus libx264) and copies
`ffmpeg.exe`, `ffprobe.exe`, and its license into `build\ffmpeg\`.

### 4. Generate the app icon (once, or after editing the design)

```powershell
python build\make_icon.py
```

Writes `build\icon.ico` (a stylised MTG card back: the five WUBRG circles ringing a
play button). The spec embeds it into the exe automatically if present, so the
Start-menu and desktop shortcuts use it. The committed `icon.ico` is reused if you
skip this step.

### 5. Build the app folder with PyInstaller

```powershell
pyinstaller build\vod_editor.spec
```

Output: `dist\VOD Editor\` — `VOD Editor.exe` plus an `_internal\` folder containing
Python, Flask, and `_internal\ffmpeg\{ffmpeg,ffprobe}.exe`.

Smoke-test it before packaging:

```powershell
"dist\VOD Editor\VOD Editor.exe"
```

A browser tab should open to the app; pick a video and process it.

### 6. Build the installer with Inno Setup

```powershell
"C:\Program Files (x86)\Inno Setup 6\ISCC.exe" build\installer.iss
```

Output: `build\Output\VODEditor-Setup.exe` — the shippable installer.

## How the pieces fit

- `vod_editor_ui.py` — Flask app + job queue (the PyInstaller entry point).
- `pipeline.py` — pure-Python editing/mastering pipeline (calls ffmpeg directly).
- `ffmpeg_locate.py` — finds the bundled `ffmpeg.exe`/`ffprobe.exe` (via `sys._MEIPASS`
  when frozen) and picks the best H.264 encoder (NVENC → QuickSync → AMF → libx264).
- `platform_win.py` — native file dialog, Explorer reveal, prevent-sleep, process-tree kill.
- `build/vod_editor.spec` — PyInstaller config (onedir, windowed, bundles ffmpeg, embeds icon.ico).
- `build/make_icon.py` — renders `build/icon.ico` (the app/shortcut icon).
- `build/installer.iss` — Inno Setup config.

## Verifying on a clean machine

Install `VODEditor-Setup.exe` on a Windows VM with **no Python and no ffmpeg**, then:
1. Launch from the Start Menu — a browser tab opens to the app.
2. Add a couple of `.mkv`/`.mp4` clips and click **Process Video** — confirm one
   continuous `_Edit.mp4` is produced next to the first input.
3. Try **Merge clips only** with two clips — confirm a single merged file.
4. Start a job, click **Stop** — confirm it cancels and Task Manager shows no leftover
   `ffmpeg.exe`.
5. Disconnect the network and repeat step 2 — it must still work fully offline.

## Notes

- **GPU encoders**: the app auto-detects NVENC/QuickSync/AMF and smoke-tests them; if
  none initialize it falls back to CPU `libx264`. Users can also force an encoder in
  Settings.
- **License**: the bundled ffmpeg is GPL; its license is installed under
  `_internal\ffmpeg\ffmpeg-LICENSE.txt` and shown by the installer.
