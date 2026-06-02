# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for VOD Editor (Windows, onedir).

Build from anywhere:
    pyinstaller build/vod_editor.spec

Produces  dist/VOD Editor/  (a folder containing "VOD Editor.exe" + an _internal
folder with Python, Flask, and the bundled ffmpeg/ffprobe). Inno Setup then wraps
that folder into an installer (see build/installer.iss).

Prereqs: build/ffmpeg/ffmpeg.exe and build/ffmpeg/ffprobe.exe must exist
(run build/fetch_ffmpeg.ps1 first).
"""

import os

spec_dir = SPECPATH                       # the build/ directory
root = os.path.dirname(spec_dir)          # repo root
ffmpeg_dir = os.path.join(spec_dir, "ffmpeg")

# Bundle ffmpeg/ffprobe as opaque data files into an "ffmpeg" subfolder of the
# app's _internal dir. ffmpeg_locate.py looks for <bundle>/ffmpeg/ffmpeg.exe.
_datas = []
for exe in ("ffmpeg.exe", "ffprobe.exe"):
    src = os.path.join(ffmpeg_dir, exe)
    if os.path.exists(src):
        _datas.append((src, "ffmpeg"))
# Ship the ffmpeg license alongside (GPL builds require it).
for lic in ("LICENSE", "LICENSE.txt", "ffmpeg-LICENSE.txt"):
    p = os.path.join(ffmpeg_dir, lic)
    if os.path.exists(p):
        _datas.append((p, "ffmpeg"))

a = Analysis(
    [os.path.join(root, "vod_editor_ui.py")],
    pathex=[root],
    binaries=[],
    datas=_datas,
    hiddenimports=["webview", "webview.platforms.winforms", "webview.platforms.mshtml",
                   "clr", "pythonnet"],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "test", "unittest"],  # not used at runtime; trims the bundle
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VOD Editor",
    console=False,            # windowed app — no console window for end users
    disable_windowed_traceback=False,
    icon=os.path.join(spec_dir, "icon.ico") if os.path.exists(
        os.path.join(spec_dir, "icon.ico")) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name="VOD Editor",        # -> dist/VOD Editor/
)
