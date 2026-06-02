#!/usr/bin/env python3
"""
ffmpeg_locate.py — find the ffmpeg/ffprobe binaries and pick a working H.264 encoder.

Resolution order for the binaries:
  1. Bundled alongside the app (PyInstaller onedir/onefile, or next to this file in dev)
  2. On PATH

Encoder selection probes `ffmpeg -encoders` and then runs a one-frame smoke test so a
hardware encoder that is *listed* but can't actually initialize (no GPU / no driver)
falls back cleanly to libx264 instead of failing the whole job.
"""

import os
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

# Preference order. nvenc/qsv/amf are the Windows hardware encoders; videotoolbox is
# included so dev-testing on macOS still gets hardware acceleration. libx264 (CPU) is
# the always-correct final fallback.
_ENCODER_PREFERENCE = [
    "h264_nvenc",
    "h264_qsv",
    "h264_amf",
    "h264_videotoolbox",
    "libx264",
]

# Hide the console window for the child process on Windows (frozen / --noconsole build).
if os.name == "nt":
    _NO_WINDOW = 0x08000000  # subprocess.CREATE_NO_WINDOW
else:
    _NO_WINDOW = 0


def _bundle_dir() -> Path:
    """Directory to search for bundled binaries."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:  # onefile extracts here
            return Path(meipass)
        return Path(sys.executable).parent  # onedir: data sits next to the exe
    return Path(__file__).resolve().parent


def _exe_name(base: str) -> str:
    return f"{base}.exe" if os.name == "nt" else base


def _find(base: str) -> str:
    name = _exe_name(base)
    bundle = _bundle_dir()
    for cand in (bundle / name, bundle / "ffmpeg" / name, bundle / "bin" / name,
                 bundle / "build" / "ffmpeg" / name):   # dev: ffmpeg staged by fetch_ffmpeg.ps1
        if cand.is_file():
            return str(cand)
    on_path = shutil.which(base)
    if on_path:
        return on_path
    raise FileNotFoundError(
        f"{base} not found. Looked in bundle dir ({bundle}) and on PATH."
    )


@lru_cache(maxsize=None)
def ffmpeg_path() -> str:
    return _find("ffmpeg")


@lru_cache(maxsize=None)
def ffprobe_path() -> str:
    return _find("ffprobe")


@lru_cache(maxsize=None)
def _available_encoders() -> frozenset:
    """Names of available video encoders, parsed from `ffmpeg -encoders`."""
    try:
        out = subprocess.run(
            [ffmpeg_path(), "-hide_banner", "-encoders"],
            capture_output=True, text=True, check=False,
            creationflags=_NO_WINDOW,
        ).stdout
    except Exception:
        return frozenset()
    names = set()
    for line in out.splitlines():
        # e.g. " V....D h264_nvenc           NVIDIA NVENC H.264 encoder"
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            names.add(parts[1])
    return frozenset(names)


@lru_cache(maxsize=None)
def _encoder_smoke_test(enc: str) -> bool:
    """Encode a single black frame to confirm the encoder actually initializes."""
    cmd = [
        ffmpeg_path(), "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=128x128:r=30:d=0.1",
        "-frames:v", "1", "-c:v", enc, "-f", "null", "-",
    ]
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30,
            creationflags=_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False


@lru_cache(maxsize=None)
def pick_h264_encoder(override: str = "") -> str:
    """
    Return the best usable H.264 encoder. `override` (e.g. "libx264") wins if set.
    Hardware encoders must pass a one-frame smoke test; otherwise we fall back.
    """
    if override:
        return override
    avail = _available_encoders()
    for enc in _ENCODER_PREFERENCE:
        if enc == "libx264":
            break  # guaranteed fallback below
        if enc in avail and _encoder_smoke_test(enc):
            return enc
    return "libx264"


@lru_cache(maxsize=None)
def has_loudnorm() -> bool:
    """Confirm the ffmpeg build includes the loudnorm filter (required for mastering)."""
    try:
        out = subprocess.run(
            [ffmpeg_path(), "-hide_banner", "-filters"],
            capture_output=True, text=True, check=False,
            creationflags=_NO_WINDOW,
        ).stdout
    except Exception:
        return False
    return any(line.split()[1:2] == ["loudnorm"] for line in out.splitlines() if line.split())


if __name__ == "__main__":
    print(f"ffmpeg:  {ffmpeg_path()}")
    print(f"ffprobe: {ffprobe_path()}")
    print(f"loudnorm available: {has_loudnorm()}")
    print(f"available H.264 encoders: "
          f"{sorted(e for e in _ENCODER_PREFERENCE if e in _available_encoders())}")
    print(f"selected encoder: {pick_h264_encoder()}")
