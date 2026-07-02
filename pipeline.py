#!/usr/bin/env python3
"""
pipeline.py — pure-Python VOD editing pipeline.

Windows-first port of the old post.sh + detect_cut.py. No bash, no auto-editor — every
stage shells ffmpeg/ffprobe directly. The four classic stages are preserved:

  Step 2   per input: all-intra normalize transcode -> freeze+silence detect -> copy-cut
           the kept segments -> concat into one edited "part"
  Step 2.5 concat the per-input parts into one continuous timeline (reliable: parts are
           normalized to an identical profile, so a stream-copy concat is safe; falls
           back to a re-encode concat if a probe ever finds a mismatch)
  Step 3   measure loudness (two-pass loudnorm)
  Step 4   final mux: copy video, apply loudnorm + AAC audio -> single output file

Also provides merge_only(): stitch already-edited files into one continuous output,
normalizing only when their formats differ.

The pipeline reports through a JobIO object (log lines, progress, cancellation, and a
hook to register the live ffmpeg process so a queue can kill the whole tree on stop),
so it drops straight into the Flask worker. It also runs standalone via the CLI.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable, Optional

from ffmpeg_locate import ffmpeg_path, ffprobe_path, has_loudnorm, pick_h264_encoder

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # subprocess.CREATE_NO_WINDOW

# Tag every encode as BT.709 limited (the SDR space OBS records in) so the H.264 VUI is
# explicit instead of "unspecified". Unspecified color is a classic cause of Premiere's
# "errors retrieving frames" and of players guessing the wrong range. This only LABELS the
# pixels — we never convert — so it is lossless for already-BT.709 footage.
_BT709_TAGS = ["-colorspace", "bt709", "-color_primaries", "bt709",
               "-color_trc", "bt709", "-color_range", "tv"]
# Some libx264 builds only propagate the matrix + range from the flags above and leave the
# primaries/transfer "unknown". Pin them straight into x264's VUI so all four fields stick.
_X264_COLOR = ["-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709"]
_LIBX264_COLOR = _BT709_TAGS + _X264_COLOR   # full, unambiguous color for libx264 encodes


class CancelledError(Exception):
    """Raised when a job is cancelled mid-pipeline."""


# ────────────────────────────────────────────────────────────────────────────
# Settings
# ────────────────────────────────────────────────────────────────────────────
@dataclass
class Settings:
    fps: str = "30000/1001"                     # output frame rate (rational; 29.97 default)
    intermediate_bitrate: str = "100M"          # VBV ceiling for the all-intra mezzanine
    intermediate_crf: int = 16                  # quality target for the mezzanine (capped by ceiling)
    intermediate_vcodec: str = ""               # "" = autodetect best H.264 encoder
    audio_mode: str = "stereo"                  # stereo|mono_left|mono_right|mono_mix
    audio_bitrate: str = "256k"
    audio_sample_rate: int = 48000
    audio_tracks_mode: str = "mixdown"          # mixdown (one track) | stems (mix + raw stems)
    mix_track: int = 1                          # 1-based OBS "master mix" track (drives cuts+loudnorm)
    final_bitrate: str = "10M"                  # VBV ceiling for the final output
    final_crf: int = 18
    final_preset: str = "medium"
    # static + silence detection
    silence_threshold: float = -45.0
    silence_duration: float = 1.0
    freeze_noise: float = 0.005
    freeze_duration: float = 1.0
    buffer_seconds: float = 0.5
    ignore_region: str = "1780:950:300:300"     # X:Y:W:H of webcam/overlay; "" disables
    work_parent_dir: str = ""                   # scratch root; "" = beside output

    @classmethod
    def from_dict(cls, d: dict) -> "Settings":
        """Build from the UI's string-keyed dict (post.sh-style env names), ignoring blanks."""
        if not d:
            return cls()
        g = lambda k: str(d.get(k, "")).strip()
        s = cls()

        def num(key, attr, cast):
            v = g(key)
            if v:
                try:
                    setattr(s, attr, cast(v))
                except ValueError:
                    pass

        def txt(key, attr):
            v = g(key)
            if v:
                setattr(s, attr, v)

        txt("FPS", "fps")
        txt("INTERMEDIATE_VIDEO_BITRATE", "intermediate_bitrate")
        num("INTERMEDIATE_CRF", "intermediate_crf", int)
        txt("INTERMEDIATE_VCODEC", "intermediate_vcodec")
        txt("AUDIO_MODE", "audio_mode")
        txt("AUDIO_BITRATE", "audio_bitrate")
        num("AUDIO_SAMPLE_RATE", "audio_sample_rate", int)
        txt("AUDIO_TRACKS_MODE", "audio_tracks_mode")
        num("MIX_TRACK", "mix_track", int)
        txt("FINAL_VIDEO_BITRATE", "final_bitrate")
        num("FINAL_CRF", "final_crf", int)
        txt("FINAL_PRESET", "final_preset")
        num("SILENCE_THRESHOLD", "silence_threshold", float)
        num("SILENCE_DURATION", "silence_duration", float)
        num("FREEZE_NOISE", "freeze_noise", float)
        num("FREEZE_DURATION", "freeze_duration", float)
        num("BUFFER_SECONDS", "buffer_seconds", float)
        # ignore region may be intentionally blank to disable
        if "IGNORE_REGION" in d:
            s.ignore_region = g("IGNORE_REGION")
        txt("WORK_PARENT_DIR", "work_parent_dir")
        return s


# ────────────────────────────────────────────────────────────────────────────
# Job IO: logging, progress, cancellation, process registration
# ────────────────────────────────────────────────────────────────────────────
@dataclass
class JobIO:
    log: Callable[[str], None] = lambda line: print(line, flush=True)
    progress: Callable[[int, str], None] = lambda pct, label="": None
    cancel: threading.Event = field(default_factory=threading.Event)
    on_proc: Callable[[Optional[subprocess.Popen]], None] = lambda proc: None

    def cancelled(self) -> bool:
        return self.cancel.is_set()


# ────────────────────────────────────────────────────────────────────────────
# Pure interval helpers (lifted from detect_cut.py — already platform-independent)
# ────────────────────────────────────────────────────────────────────────────
def intersect_intervals(a_list, b_list):
    """Return segments where both lists overlap."""
    result = []
    for a_start, a_end in a_list:
        for b_start, b_end in b_list:
            lo = max(a_start, b_start)
            hi = min(a_end, b_end)
            if hi > lo:
                result.append((lo, hi))
    result.sort()
    return result


def merge_intervals(ivs):
    """Merge overlapping/adjacent intervals."""
    if not ivs:
        return []
    ivs = sorted(ivs)
    merged = [ivs[0]]
    for start, end in ivs[1:]:
        if start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def invert_intervals(cut_ivs, duration, buffer, log=lambda *_: None):
    """Given cut intervals, return the keep intervals, padded outward by `buffer`."""
    if not cut_ivs:
        return [(0.0, duration)]
    keep = []
    prev_end = 0.0
    for cut_start, cut_end in cut_ivs:
        if cut_start > prev_end:
            keep.append((prev_end, cut_start))
        prev_end = cut_end
    if prev_end < duration:
        keep.append((prev_end, duration))
    if not keep:
        log("[!] entire video would be cut — keeping everything.")
        return [(0.0, duration)]
    if buffer > 0:
        keep = merge_intervals(
            [(max(0.0, s - buffer), min(duration, e + buffer)) for s, e in keep]
        )
    return keep


# ────────────────────────────────────────────────────────────────────────────
# Pipeline
# ────────────────────────────────────────────────────────────────────────────
def _parse_fps(value) -> tuple[int, int]:
    """Parse an fps spec into an exact (numerator, denominator).

    Accepts a rational ("30000/1001"), an integer ("60"/"60.0"), or a decimal.
    Decimal NTSC/film rates (29.97, 59.94, 23.976, 47.952, 119.88, …) map to their
    exact k*1000/1001 form instead of being rounded to an integer, so the frame/sample
    grid stays both small AND correct. Any other decimal falls back to an exact reduced
    fraction. The result is used for BOTH the grid math and every ffmpeg rate flag, so
    the encoded frame rate can never disagree with the grid."""
    s = str(value).strip()
    if "/" in s:
        n, d = s.split("/", 1)
        n, d = int(n), int(d)
        return (n, d) if (n > 0 and d > 0) else (30, 1)
    f = float(s)
    if abs(f - round(f)) < 1e-6:                     # exact integer fps
        return int(round(f)), 1
    k = round(f * 1001 / 1000)                        # NTSC/film family k*1000/1001
    if k > 0 and abs(f - k * 1000 / 1001) < 1e-3:
        return k * 1000, 1001
    fr = Fraction(s).limit_denominator(1_000_000)     # exact decimal fallback
    return fr.numerator, fr.denominator


class Pipeline:
    def __init__(self, settings: Settings, io: Optional[JobIO] = None):
        self.s = settings
        self.io = io or JobIO()
        self.ffmpeg = ffmpeg_path()
        self.ffprobe = ffprobe_path()
        self.encoder = pick_h264_encoder(settings.intermediate_vcodec)

    # ---- logging ----
    def log(self, line: str):
        self.io.log(line)

    def _check_cancel(self):
        if self.io.cancelled():
            raise CancelledError("Job cancelled")

    # ---- subprocess driver ----
    _PROGRESS_RE = re.compile(r"time=(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?")

    def _run(self, cmd, step="", total_secs: float = 0.0,
             band: Optional[tuple] = None) -> str:
        """
        Run an ffmpeg/ffprobe command, streaming output to the log. Returns the captured
        non-progress output text (for parsing freeze/silence/loudnorm results).

        `band`=(lo,hi) maps the encode's local 0-100% (derived from ffmpeg's time= vs
        total_secs) into a global progress band.
        """
        self._check_cancel()
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            creationflags=_NO_WINDOW,
            start_new_session=(os.name != "nt"),
        )
        self.io.on_proc(proc)

        captured: list[str] = []
        last_pct = -1
        pending = ""
        stream = proc.stdout
        try:
            while True:
                data = stream.read(512)
                if not data:
                    break
                pending += data
                parts = re.split(r"[\r\n]", pending)
                pending = parts.pop()
                for line in parts:
                    if not line:
                        continue
                    m = self._PROGRESS_RE.search(line)
                    if m and "time=" in line:
                        # progress stat line: drive the bar, don't accumulate the spam
                        if band and total_secs > 0:
                            h, mm, ss, frac = m.group(1), m.group(2), m.group(3), m.group(4) or "0"
                            secs = int(h) * 3600 + int(mm) * 60 + int(ss) + float("0." + frac)
                            local = min(100, int(secs / total_secs * 100))
                            gpct = int(band[0] + (band[1] - band[0]) * local / 100)
                            if gpct > last_pct:
                                last_pct = gpct
                                self.io.progress(gpct, step)
                    else:
                        captured.append(line)
                        if re.search(r"\berror\b|Error|ERROR|Invalid|Failed|failed|"
                                     r"Traceback|Exception", line):
                            self.log(line)
        finally:
            proc.wait()
            self.io.on_proc(None)
        if self.io.cancelled():
            raise CancelledError("Job cancelled")
        if proc.returncode != 0:
            tail = "\n".join(captured[-25:])
            raise RuntimeError(f"ffmpeg failed ({step}, rc={proc.returncode}):\n{tail}")
        return "\n".join(captured)

    # ---- probing ----
    def probe_duration(self, path: str) -> float:
        r = subprocess.run(
            [self.ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, creationflags=_NO_WINDOW,
        )
        try:
            return float(r.stdout.strip() or "0")
        except ValueError:
            return 0.0

    def probe_video_params(self, path: str) -> dict:
        """Return {width,height,fps,pix_fmt,vcodec,acodec,sample_rate,channels}."""
        r = subprocess.run(
            [self.ffprobe, "-v", "error",
             "-show_entries",
             "stream=codec_type,codec_name,width,height,r_frame_rate,pix_fmt,"
             "sample_rate,channels",
             "-of", "default=nw=1", path],
            capture_output=True, text=True, creationflags=_NO_WINDOW,
        )
        info: dict = {}
        cur = None
        for line in r.stdout.splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k == "codec_type":
                cur = v
            elif cur == "video" and k == "width":
                info["width"] = int(v or 0)
            elif cur == "video" and k == "height":
                info["height"] = int(v or 0)
            elif cur == "video" and k == "r_frame_rate":
                info["fps"] = v
            elif cur == "video" and k == "pix_fmt":
                info["pix_fmt"] = v
            elif cur == "video" and k == "codec_name":
                info["vcodec"] = v
            elif cur == "audio" and k == "codec_name":
                info["acodec"] = v
            elif cur == "audio" and k == "sample_rate":
                info["sample_rate"] = v
            elif cur == "audio" and k == "channels":
                info["channels"] = int(v or 0)
        return info

    def probe_audio_count(self, path: str) -> int:
        """Number of audio streams in a file (OBS can record up to 6 tracks)."""
        r = subprocess.run(
            [self.ffprobe, "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", path],
            capture_output=True, text=True, creationflags=_NO_WINDOW,
        )
        return sum(1 for ln in r.stdout.splitlines() if ln.strip())

    def probe_audio_titles(self, path: str) -> list:
        """Per-audio-stream titles in stream order ('' when a track is untitled). OBS names
        like 'Mic'/'Desktop' survive the MKV chain but must be re-applied at the MP4 mux."""
        r = subprocess.run(
            [self.ffprobe, "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index:stream_tags=title",
             "-of", "default=nw=1", path],
            capture_output=True, text=True, creationflags=_NO_WINDOW,
        )
        titles: list = []
        for line in r.stdout.splitlines():
            if line.startswith("index="):
                titles.append("")
            elif line.startswith("TAG:title=") and titles:
                titles[-1] = line.split("=", 1)[1]
        return titles

    # ---- normalization filter ----
    def _norm_vfilter(self, target_w: int, target_h: int) -> str:
        """Scale-to-fit + pad to a fixed canvas, lock fps + pixel format + SAR."""
        return (
            f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"setsar=1,fps={self._fps_str()},format=yuv420p"
        )

    # ---- Step 2a: all-intra normalize transcode ----
    def transcode_intermediate(self, in_file: str, scratch: str,
                               target_w: int, target_h: int,
                               band=(0, 50)) -> str:
        """
        Re-encode the input to an all-intra (every-frame-a-keyframe) mezzanine,
        normalized to a canonical video+audio profile so later copy-cuts are
        frame-accurate and every part is concat-compatible.
        """
        dur = self.probe_duration(in_file)
        fd, intermediate = tempfile.mkstemp(prefix="vod_intra_", suffix=".mkv", dir=scratch)
        os.close(fd)
        vf = self._norm_vfilter(target_w, target_h)
        ceiling = self.s.intermediate_bitrate
        # Audio mapping depends on the output mode. Mixdown carries ONLY the master mix
        # track (the rest are dropped anyway). Stems carries every track so they all get
        # cut on the same grid and survive into the final file with their native layout.
        if self.s.audio_tracks_mode == "stems":
            audio_map = ["-map", "0:a?"]
            audio_args = ["-c:a", "flac", "-ar", str(self.s.audio_sample_rate)]
        else:
            naud = self.probe_audio_count(in_file)
            mix0 = self._clamp_primary(naud)
            if naud > 0 and self.s.mix_track - 1 != mix0:
                self.log(f"[!] Mix track {self.s.mix_track} not present "
                         f"({naud} track(s)) — using track {mix0 + 1}.")
            audio_map = ["-map", f"0:a:{mix0}?"]
            audio_args = ["-c:a", "flac", "-ar", str(self.s.audio_sample_rate), "-ac", "2"]
        cmd = [
            self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info", "-stats",
            "-i", in_file,
            "-map", "0:v:0", *audio_map,
            "-vf", vf,
            # All-intra (every frame a keyframe) keeps copy-cuts frame-accurate. A
            # capped-CRF encode holds visual quality while a VBV ceiling stops the
            # mezzanine from ballooning — it only needs to feed the final encode.
            "-c:v", "libx264", "-preset", "ultrafast",
            "-crf", str(self.s.intermediate_crf),
            "-maxrate", ceiling, "-bufsize", _double_rate(ceiling),
            "-g", "1", *_LIBX264_COLOR,
            *audio_args,
            "-y", intermediate,
        ]
        self.log(f"[i] Normalizing + all-intra transcode "
                 f"(libx264 crf={self.s.intermediate_crf}, ≤{ceiling} "
                 f"@ {target_w}x{target_h}@{self.s.fps}) …")
        self._run(cmd, step="Transcoding", total_secs=dur, band=band)
        return intermediate

    # ---- Step 2b: detection ----
    def detect_intervals(self, src: str, duration: float, band=(50, 80)):
        """Single ffmpeg pass: freezedetect (+ optional region mask) and silencedetect."""
        vf_parts = []
        if self.s.ignore_region:
            try:
                x, y, w, h = self.s.ignore_region.split(":")
                vf_parts.append(f"drawbox=x={x}:y={y}:w={w}:h={h}:color=black:t=fill")
            except ValueError:
                self.log(f"[!] Ignoring malformed IGNORE_REGION: {self.s.ignore_region}")
        vf_parts.append(
            f"freezedetect=noise={self.s.freeze_noise}:d={self.s.freeze_duration}"
        )
        # Silence is judged on the mix track only (the one that represents "is anyone
        # talking"); freeze on the video. In mixdown that's the lone audio track.
        primary = self._primary_audio_index(src)
        cmd = [
            self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info", "-stats",
            "-i", src,
            "-map", "0:v:0", "-map", f"0:a:{primary}?",
            "-vf", ",".join(vf_parts),
            "-af", f"silencedetect=n={self.s.silence_threshold}dB:d={self.s.silence_duration}",
            "-f", "null", "-",
        ]
        self.log("[i] Running static+silence analysis pass …")
        out = self._run(cmd, step="Detecting", total_secs=duration, band=band)

        freeze_starts = [float(m) for m in re.findall(r"freeze_start: (\S+)", out)]
        freeze_ends = [float(m) for m in re.findall(r"freeze_end: (\S+)", out)]
        while len(freeze_ends) < len(freeze_starts):
            freeze_ends.append(duration)
        sil_starts = [float(m) for m in re.findall(r"silence_start: (\S+)", out)]
        sil_ends = [float(m) for m in re.findall(r"silence_end: (\S+)", out)]
        while len(sil_ends) < len(sil_starts):
            sil_ends.append(duration)
        freeze_ivs = list(zip(freeze_starts, freeze_ends))
        silence_ivs = list(zip(sil_starts, sil_ends))
        self.log(f"[i] Freeze intervals: {len(freeze_ivs)}  "
                 f"Silence intervals: {len(silence_ivs)}")
        return freeze_ivs, silence_ivs

    # ---- helpers for frame-accurate, drift-free cutting ----
    def _fps_rational(self) -> tuple[int, int]:
        return _parse_fps(self.s.fps)

    def _fps_str(self) -> str:
        """Canonical 'num/den' fps for every ffmpeg rate flag, so the encoded frame
        rate exactly matches the grid math even when fps was given as a decimal."""
        n, d = self._fps_rational()
        return f"{n}/{d}"

    def _grid_frames(self) -> int:
        """Smallest run of whole video frames that is ALSO a whole number of audio
        samples. At 30000/1001 fps + 48 kHz this is 5 frames (= 8008 samples): a
        single frame is SR*den/num = 1601.6 samples, so only multiples of 5 frames
        land on an exact sample boundary. Cutting on this grid makes every segment
        span an integer number of BOTH frames and samples — the only way to drive
        per-segment A/V residue (and thus accumulated drift) to exactly zero. For an
        exact-integer fps (e.g. 30 @ 48 kHz) this collapses to 1 frame."""
        num, den = self._fps_rational()
        sr = int(self.s.audio_sample_rate)
        return num // math.gcd(num, sr * den)

    def _snap_to_grid(self, t: float) -> float:
        """Round t to the nearest frame/sample common boundary (see _grid_frames)."""
        num, den = self._fps_rational()
        period = self._grid_frames() * den / num
        return round(t / period) * period

    def _keyint(self) -> int:
        """Whole frames per second, used to place a keyframe ~every 2 s (a regular,
        closed-ish GOP that NLEs seek reliably and YouTube prefers)."""
        num, den = self._fps_rational()
        return max(1, round(num / den))

    def _clamp_primary(self, naud: int) -> int:
        """0-based index of the user's mix track, clamped to the tracks actually present."""
        if naud <= 0:
            return 0
        return max(0, min(self.s.mix_track - 1, naud - 1))

    def _primary_audio_index(self, processed_path: str) -> int:
        """Mix-track index within an already-processed file. In mixdown that file holds the
        single master track (→ 0); in stems it holds every track in input order, so the
        clamped mix_track applies directly."""
        return self._clamp_primary(self.probe_audio_count(processed_path))

    # ---- Step 2c: cut kept segments + concat into one part ----
    def cut_and_concat(self, src: str, keep_ivs, out_file: str, scratch: str):
        seg_dir = tempfile.mkdtemp(prefix="vod_seg_", dir=scratch)
        seg_files = []
        try:
            for i, (raw_start, raw_end) in enumerate(keep_ivs):
                self._check_cancel()
                # Snap BOTH endpoints to the frame/sample common grid so each segment
                # spans an integer number of video frames AND audio samples. The keep
                # boundaries already sit ~`buffer_seconds` deep inside silent+static
                # dead air, so rounding them by up to half a grid step (~83 ms here)
                # never clips real content.
                start = self._snap_to_grid(raw_start)
                end   = self._snap_to_grid(raw_end)
                if end <= start:
                    continue
                dur = end - start
                num, den = self._fps_rational()
                nframes = round(dur * num / den)     # exact frame count (a grid multiple)
                seg = os.path.join(seg_dir, f"seg_{i:04d}.mkv")
                # Fast container pre-roll (input -ss) then an accurate seek (output -ss
                # = remainder) so the segment starts at exactly `start`.
                input_seek = max(0.0, start - 2.0)
                remainder  = start - input_seek
                # Re-encode each segment to CFR — do NOT stream-copy the video. A copy
                # cut cannot guarantee an exact frame count at an arbitrary boundary, and
                # even a CFR re-encode bounded only by -t will occasionally emit one extra
                # frame when the cut duration lands exactly on a frame boundary (float
                # rounding). Either knocks the segment off the grid and reintroduces
                # fractional-sample drift that accumulates over many cuts. So we pin the
                # video to EXACTLY `nframes` with -frames:v (a grid multiple) while -t
                # lets the FLAC audio run the matching duration -> integer sample count.
                # Result: per-segment A/V mismatch is literally 0. libx264 (not the
                # hardware encoder) is used for deterministic frame timing; these
                # segments are an intermediate, re-encoded again at the final mux.
                # Map video + EVERY audio track: in stems mode all of them must be cut on
                # the same grid; in mixdown the intermediate only has the one track. No
                # -ac here — preserve whatever channel layout the intermediate normalized to.
                cmd = [
                    self.ffmpeg, "-hide_banner", "-loglevel", "error",
                    "-ss", f"{input_seek:.6f}", "-i", src,
                    "-ss", f"{remainder:.6f}", "-t", f"{dur:.6f}",
                    "-frames:v", str(nframes),
                    "-map", "0:v:0", "-map", "0:a?",
                    "-fps_mode", "cfr", "-r", self._fps_str(),
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-crf", str(self.s.intermediate_crf),
                    "-g", "1", "-pix_fmt", "yuv420p", *_LIBX264_COLOR,
                    "-c:a", "flac", "-ar", str(self.s.audio_sample_rate),
                    "-avoid_negative_ts", "make_zero",
                    "-y", seg,
                ]
                self._run(cmd, step="Cutting segments")
                seg_files.append(seg)
                if (i + 1) % 25 == 0:
                    self.log(f"[i] Extracted {i + 1}/{len(keep_ivs)} segments")
            concat_list = os.path.join(seg_dir, "concat.txt")
            with open(concat_list, "w") as f:
                for seg in seg_files:
                    f.write(f"file '{seg}'\n")
            cmd = [
                self.ffmpeg, "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", concat_list,
                "-map", "0:v:0", "-map", "0:a?",   # keep EVERY audio track (stems)
                "-c", "copy", "-y", out_file,
            ]
            self._run(cmd, step="Joining segments")
        finally:
            for seg in seg_files:
                _silent_remove(seg)
            _silent_remove(os.path.join(seg_dir, "concat.txt"))
            _silent_rmdir(seg_dir)

    def edit_one_file(self, in_file: str, out_file: str, scratch: str,
                      target_w: int, target_h: int, band=(0, 100)):
        """Full per-input edit: normalize/all-intra -> detect -> cut -> concat one part."""
        span = band[1] - band[0]
        tx_band = (band[0], band[0] + int(span * 0.55))
        det_band = (tx_band[1], band[0] + int(span * 0.9))
        intermediate = self.transcode_intermediate(
            in_file, scratch, target_w, target_h, band=tx_band)
        try:
            dur = self.probe_duration(intermediate)
            freeze_ivs, silence_ivs = self.detect_intervals(intermediate, dur, band=det_band)
            cut_ivs = merge_intervals(intersect_intervals(freeze_ivs, silence_ivs))
            self.log(f"[i] Static+silent segments to cut: {len(cut_ivs)}")
            keep_ivs = invert_intervals(cut_ivs, dur, self.s.buffer_seconds, log=self.log)
            kept = sum(e - s for s, e in keep_ivs)
            self.log(f"[i] Keeping {len(keep_ivs)} segment(s), ~{kept:.1f}s of footage")
            self.cut_and_concat(intermediate, keep_ivs, out_file, scratch)
            self.io.progress(band[1], "Edited")
        finally:
            _silent_remove(intermediate)

    # ---- Step 2.5: concat parts (reliable) ----
    def concat_parts(self, parts: list[str], out_file: str, scratch: str):
        """Stream-copy concat when parts share a profile; re-encode concat otherwise."""
        if len(parts) == 1:
            # single part: just move/copy it forward (keeping every audio track)
            cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error",
                   "-i", parts[0], "-map", "0:v:0", "-map", "0:a?",
                   "-c", "copy", "-y", out_file]
            self._run(cmd, step="Finalizing edit")
            return
        uniform = self._parts_are_uniform(parts)
        concat_list = os.path.join(scratch, "concat_parts.txt")
        with open(concat_list, "w") as f:
            for p in parts:
                f.write(f"file '{p}'\n")
        if uniform:
            self.log("[i] Concatenating edited parts (stream copy) …")
            cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error",
                   "-f", "concat", "-safe", "0", "-i", concat_list,
                   "-map", "0:v:0", "-map", "0:a?",   # keep every audio track (stems)
                   "-c", "copy", "-y", out_file]
        else:
            self.log("[!] Parts differ in format — re-encoding concat for a clean join …")
            n = len(parts)
            a = self.probe_audio_count(parts[0])   # tracks per part (uniform in stems)
            inputs = []
            for p in parts:
                inputs += ["-i", p]
            # Feed every stream of every part into one concat filter so all audio tracks
            # survive: [i:v][i:a:0]…[i:a:a-1] per part -> 1 video + a audio outputs.
            streams = "".join(
                f"[{i}:v:0]" + "".join(f"[{i}:a:{j}]" for j in range(a))
                for i in range(n)
            )
            outs = "[v]" + "".join(f"[a{j}]" for j in range(a))
            filt = f"{streams}concat=n={n}:v=1:a={a}{outs}"
            maps = ["-map", "[v]"]
            for j in range(a):
                maps += ["-map", f"[a{j}]"]
            acodec = (["-c:a", "flac", "-ar", str(self.s.audio_sample_rate)] if a else [])
            cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "info", "-stats",
                   *inputs, "-filter_complex", filt, *maps,
                   "-c:v", self.encoder, "-b:v", self.s.intermediate_bitrate,
                   *acodec, "-y", out_file]
        self._run(cmd, step="Concatenating parts")
        _silent_remove(concat_list)

    def _parts_are_uniform(self, parts: list[str]) -> bool:
        keys = ("width", "height", "fps", "pix_fmt", "vcodec", "acodec",
                "sample_rate", "channels")
        first = None
        for p in parts:
            info = {k: self.probe_video_params(p).get(k) for k in keys}
            if first is None:
                first = info
            elif info != first:
                return False
        return True

    # ---- Step 3: measure loudness ----
    def _pre_audio_filter(self) -> str:
        return {
            "stereo": "",
            "mono_left": "pan=mono|c0=FL",
            "mono_right": "pan=mono|c0=FR",
            "mono_mix": "pan=mono|c0=0.5*FL+0.5*FR",
        }.get(self.s.audio_mode, "")

    def measure_loudness(self, src: str, band=(80, 90)) -> Optional[dict]:
        core = "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=summary"
        pre = self._pre_audio_filter()
        af = f"{pre},{core}" if pre else core
        dur = self.probe_duration(src)
        primary = self._primary_audio_index(src)
        cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info", "-stats",
               "-i", src, "-map", f"0:a:{primary}?", "-vn", "-sn", "-dn",
               "-af", af, "-f", "null", "-"]
        self.log("[i] Measuring loudness …")
        out = self._run(cmd, step="Measuring loudness", total_secs=dur, band=band)

        def grab(label):
            m = re.search(rf"{label}:\s*(\S+)", out)
            return m.group(1) if m else None

        vals = {
            "measured_I": grab("Input Integrated"),
            "measured_TP": grab("Input True Peak"),
            "measured_LRA": grab("Input LRA"),
            "measured_thresh": grab("Input Threshold"),
            "offset": grab("Target Offset"),
        }
        bad = {"-inf", "inf", "+inf", "nan", "NaN", "NAN", None}
        if any(v in bad for v in vals.values()):
            self.log("[!] Loudness measurement incomplete — using one-pass loudnorm.")
            return None
        self.log(f"[i] Measured I={vals['measured_I']} TP={vals['measured_TP']} "
                 f"LRA={vals['measured_LRA']}")
        return vals

    # ---- Step 4: final output ----
    def final_mux(self, src: str, out_file: str, loud: Optional[dict], band=(90, 100),
                  video_mode: str = "reencode"):
        mode = video_mode
        pre = self._pre_audio_filter()
        if loud:
            core = ("loudnorm=I=-16:TP=-1.5:LRA=11:"
                    f"measured_I={loud['measured_I']}:measured_TP={loud['measured_TP']}:"
                    f"measured_LRA={loud['measured_LRA']}:"
                    f"measured_thresh={loud['measured_thresh']}:offset={loud['offset']}")
        else:
            core = "loudnorm=I=-16:TP=-1.5:LRA=11"
        af = f"{pre},{core}" if pre else core
        dur = self.probe_duration(src)

        cmd = [self.ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "info", "-stats",
               "-i", src, "-map", "0:v:0"]
        # ---- video ----
        if mode == "reencode":
            # The universal-delivery encode. Capped CRF gives a YouTube-ready bitrate, and
            # the rest is the metadata every NLE/player needs but that ffmpeg otherwise
            # leaves out: an explicit BT.709 VUI, a regular ~2 s closed GOP, and (below) a
            # front-loaded moov atom. Together these are what stop Premiere's repeated
            # "errors retrieving frames". Kept on libx264 for deterministic, compatible output.
            kf = self._keyint()
            cmd += ["-fps_mode", "cfr", "-r", self._fps_str(),
                    "-c:v", "libx264", "-crf", str(self.s.final_crf),
                    "-maxrate", self.s.final_bitrate,
                    "-bufsize", _double_rate(self.s.final_bitrate),
                    "-preset", self.s.final_preset, "-profile:v", "high",
                    "-pix_fmt", "yuv420p",
                    "-g", str(2 * kf), "-keyint_min", str(kf), "-sc_threshold", "0",
                    "-bf", "2", *_LIBX264_COLOR]
        else:  # "copy" — internal only (merge-only stitching of already-finished clips)
            cmd += ["-c:v", "copy"]
        if out_file.lower().endswith((".mp4", ".mov", ".m4v")):
            cmd += ["-movflags", "+faststart"]   # moov atom up front
        # ---- audio ----
        if self.s.audio_tracks_mode == "stems":
            # Keep every track. The mix track gets loudnorm (+ optional mono pan) and is the
            # default; the rest pass through as raw, sample-aligned editing stems.
            naud = self.probe_audio_count(src)
            cmd += ["-map", "0:a?"]
            if naud > 0:
                primary = self._clamp_primary(naud)
                if self.s.mix_track - 1 != primary:
                    self.log(f"[!] Mix track {self.s.mix_track} not present "
                             f"({naud} track(s)) — using track {primary + 1}.")
                cmd += ["-c:a", "aac", "-b:a", self.s.audio_bitrate,
                        "-ar", str(self.s.audio_sample_rate),
                        f"-filter:a:{primary}", af]
                # Default-track + re-apply OBS track names (MP4 drops them otherwise).
                titles = self.probe_audio_titles(src)
                for i in range(naud):
                    cmd += [f"-disposition:a:{i}", "default" if i == primary else "0"]
                    if i < len(titles) and titles[i]:
                        cmd += [f"-metadata:s:a:{i}", f"title={titles[i]}"]
                adesc = f"{naud}-track ({primary + 1}=mix + stems)"
            else:
                adesc = "no audio"
        else:  # mixdown — the single (already-selected) master track
            cmd += ["-map", "0:a:0?", "-af", af,
                    "-c:a", "aac", "-b:a", self.s.audio_bitrate,
                    "-ar", str(self.s.audio_sample_rate)]
            if self.s.audio_mode != "stereo":
                cmd += ["-ac", "1"]
            adesc = "mixdown"
        cmd += [out_file]
        vdesc = f"reencode ≤{self.s.final_bitrate}" if mode == "reencode" else "copy"
        self.log(f"[i] Final output (video {vdesc}, audio {adesc}, AAC + loudnorm) …")
        self._run(cmd, step="Final output", total_secs=dur, band=band)

    # ---- orchestration ----
    def process(self, inputs: list[str], out_file: str) -> str:
        """Full edit+master pipeline for one or more inputs -> single output file."""
        if not has_loudnorm():
            raise RuntimeError("This ffmpeg build lacks the loudnorm filter.")
        scratch = self._make_scratch(out_file)
        try:
            # Canonical profile derived from the first input (the dominant recording format)
            p0 = self.probe_video_params(inputs[0])
            tw, th = p0.get("width") or 1920, p0.get("height") or 1080
            self.log(f"[i] Canonical profile: {tw}x{th}@{self.s.fps}, "
                     f"encoder={self.encoder}")

            n = len(inputs)
            parts = []
            edit_band_total = 75  # 0..75% is per-file editing
            for idx, in_file in enumerate(inputs):
                self._check_cancel()
                lo = int(edit_band_total * idx / n)
                hi = int(edit_band_total * (idx + 1) / n)
                self.log(f"####### Editing [{idx + 1}/{n}] {os.path.basename(in_file)}")
                part = os.path.join(scratch, f"part{idx:02d}.mkv")
                self.edit_one_file(in_file, part, scratch, tw, th, band=(lo, hi))
                parts.append(part)

            self._check_cancel()
            self.log("####### Concatenating edited parts …")
            edited = os.path.join(scratch, "edited_combined.mkv")
            self.concat_parts(parts, edited, scratch)
            self.io.progress(80, "Concatenated")
            for p in parts:
                _silent_remove(p)

            loud = self.measure_loudness(edited, band=(80, 90))
            self._check_cancel()
            self.final_mux(edited, out_file, loud, band=(90, 100))
            _silent_remove(edited)

            self.io.progress(100, "Complete")
            self.log(f"Processing complete. Final file saved as: {out_file}")
            return out_file
        finally:
            _silent_rmdir(scratch)

    def merge_only(self, inputs: list[str], out_file: str,
                   normalize_loudness: bool = False) -> str:
        """Stitch already-edited files into one continuous output (no cutting)."""
        scratch = self._make_scratch(out_file)
        try:
            self.log(f"####### Merge-only: stitching {len(inputs)} file(s) …")
            uniform = self._parts_are_uniform(inputs)
            target = out_file if not normalize_loudness else os.path.join(scratch, "merged.mkv")
            if uniform:
                concat_list = os.path.join(scratch, "merge.txt")
                with open(concat_list, "w") as f:
                    for p in inputs:
                        f.write(f"file '{os.path.abspath(p)}'\n")
                self.log("[i] Inputs share a profile — stream-copy concat.")
                self._run([self.ffmpeg, "-hide_banner", "-loglevel", "error",
                           "-f", "concat", "-safe", "0", "-i", concat_list,
                           "-map", "0:v:0", "-map", "0:a?",
                           "-c", "copy", "-y", target], step="Merging")
            else:
                # normalize each to a common profile, then concat
                p0 = self.probe_video_params(inputs[0])
                tw, th = p0.get("width") or 1920, p0.get("height") or 1080
                self.log(f"[!] Inputs differ — normalizing to {tw}x{th}@{self.s.fps} "
                         f"before merge.")
                norm_parts = []
                for idx, p in enumerate(inputs):
                    lo, hi = int(90 * idx / len(inputs)), int(90 * (idx + 1) / len(inputs))
                    np_ = self.transcode_intermediate(p, scratch, tw, th, band=(lo, hi))
                    norm_parts.append(np_)
                self.concat_parts(norm_parts, target, scratch)
                for np_ in norm_parts:
                    _silent_remove(np_)
            if normalize_loudness:
                loud = self.measure_loudness(target, band=(90, 95))
                # Merge stitches already-finished clips: re-normalize audio but keep
                # the video as-is rather than re-compressing it to the final ceiling.
                self.final_mux(target, out_file, loud, band=(95, 100), video_mode="copy")
                _silent_remove(target)
            self.io.progress(100, "Complete")
            self.log(f"Processing complete. Final file saved as: {out_file}")
            return out_file
        finally:
            _silent_rmdir(scratch)

    def _make_scratch(self, out_file: str) -> str:
        parent = (self.s.work_parent_dir or os.path.dirname(os.path.abspath(out_file))
                  or tempfile.gettempdir())
        os.makedirs(parent, exist_ok=True)
        return tempfile.mkdtemp(prefix="vodedit_", dir=parent)


# ────────────────────────────────────────────────────────────────────────────
# small fs helpers
# ────────────────────────────────────────────────────────────────────────────
def _double_rate(rate: str) -> str:
    """'18M' -> '36M', '800k' -> '1600k'. Used for the VBV bufsize (2x the ceiling)."""
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgG]?)\s*$", rate or "")
    if not m:
        return rate
    val = float(m.group(1)) * 2
    if val.is_integer():
        val = int(val)
    return f"{val}{m.group(2)}"


def _silent_remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _silent_rmdir(path):
    try:
        import shutil
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def default_output_for(first_input: str, ext: str = "mp4") -> str:
    p = Path(first_input)
    return str(p.with_name(f"{p.stem}_Edit.{ext}"))


# ────────────────────────────────────────────────────────────────────────────
# CLI
# ────────────────────────────────────────────────────────────────────────────
def _build_argparser():
    ap = argparse.ArgumentParser(description="Edit + master MTGO VODs (pure-Python pipeline)")
    ap.add_argument("inputs", nargs="+", help="Input video file(s)")
    ap.add_argument("-o", "--output", default="", help="Output path (default: <first>_Edit.mp4)")
    ap.add_argument("--merge-only", action="store_true",
                    help="Just stitch the inputs into one file (no cutting)")
    ap.add_argument("--merge-loudnorm", action="store_true",
                    help="With --merge-only, also re-normalize loudness")
    ap.add_argument("--silence-threshold", type=float)
    ap.add_argument("--silence-duration", type=float)
    ap.add_argument("--freeze-noise", type=float)
    ap.add_argument("--freeze-duration", type=float)
    ap.add_argument("--buffer", type=float, dest="buffer_seconds")
    ap.add_argument("--ignore-region")
    ap.add_argument("--fps", help="output frame rate, e.g. 30 or 30000/1001")
    ap.add_argument("--vbitrate", dest="intermediate_bitrate")
    ap.add_argument("--final-bitrate", dest="final_bitrate")
    ap.add_argument("--vcodec", dest="intermediate_vcodec")
    ap.add_argument("--audio-mode")
    ap.add_argument("--audio-tracks-mode", dest="audio_tracks_mode",
                    choices=["mixdown", "stems"],
                    help="mixdown (one track) or stems (mix + raw stems)")
    ap.add_argument("--mix-track", dest="mix_track", type=int,
                    help="1-based OBS master-mix track (drives cuts + loudnorm)")
    ap.add_argument("--work-dir", dest="work_parent_dir")
    return ap


def main(argv=None):
    args = _build_argparser().parse_args(argv)
    s = Settings()
    for attr in ("silence_threshold", "silence_duration", "freeze_noise",
                 "freeze_duration", "buffer_seconds", "ignore_region", "fps",
                 "intermediate_bitrate", "final_bitrate", "intermediate_vcodec",
                 "audio_mode", "audio_tracks_mode", "mix_track", "work_parent_dir"):
        v = getattr(args, attr, None)
        if v is not None:
            setattr(s, attr, v)
    out = args.output or default_output_for(args.inputs[0])
    pipe = Pipeline(s)
    if args.merge_only:
        pipe.merge_only(args.inputs, out, normalize_loudness=args.merge_loudnorm)
    else:
        pipe.process(args.inputs, out)


if __name__ == "__main__":
    # The log lines contain non-cp1252 glyphs (≤, …); force UTF-8 so a direct CLI run on a
    # Windows console doesn't die printing its own output. (The GUI logs in-process instead.)
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    try:
        main()
    except CancelledError:
        print("[i] Cancelled.", flush=True)
        sys.exit(130)
    except Exception as exc:  # surface a clean error for the CLI
        print(f"[!] Error: {exc}", flush=True)
        sys.exit(1)
