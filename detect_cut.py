#!/usr/bin/env python3
"""
detect_cut.py — cut video segments that are BOTH silent AND visually static.

Usage:
  python3 detect_cut.py input.mkv --output out.mkv [options]

Options:
  --output PATH             Output file path (required)
  --silence-threshold DB    Audio silence threshold in dB, e.g. -45  (default: -45)
  --silence-duration SEC    Minimum seconds of silence to flag         (default: 1.5)
  --freeze-noise FLOAT      Freeze detection sensitivity 0.0–1.0       (default: 0.001)
  --freeze-duration SEC     Minimum seconds of freeze to flag          (default: 1.5)
  --buffer SEC              Seconds to pad around each kept segment    (default: 0.5)
  --ignore-region X:Y:W:H   Pixel region to black-out before freeze    (default: none)
                            analysis, e.g. "1720:880:200:200" for a
                            webcam in the bottom-right corner.
  --ffmpeg PATH             Path to ffmpeg binary                      (default: ffmpeg)
  --ffprobe PATH            Path to ffprobe binary                     (default: ffprobe)
"""

import argparse
import re
import subprocess
import sys


def parse_args():
    p = argparse.ArgumentParser(description="Cut silent+static segments from video")
    p.add_argument("input", help="Input video file")
    p.add_argument("--output", required=True, help="Output video file")
    p.add_argument("--silence-threshold", type=float, default=-45, metavar="DB")
    p.add_argument("--silence-duration",  type=float, default=1.5,  metavar="SEC")
    p.add_argument("--freeze-noise",      type=float, default=0.001, metavar="FLOAT")
    p.add_argument("--freeze-duration",   type=float, default=1.5,  metavar="SEC")
    p.add_argument("--buffer",            type=float, default=0.5,  metavar="SEC")
    p.add_argument("--ignore-region",     default="",  metavar="X:Y:W:H")
    p.add_argument("--ffmpeg",            default="ffmpeg")
    p.add_argument("--ffprobe",           default="ffprobe")
    # All-intra intermediate: re-encode the input once to an all-keyframe
    # mezzanine so that copy-cuts are frame-accurate and never stutter.
    p.add_argument("--intermediate-codec",   default="h264_videotoolbox",
                   help="Video codec for the all-intra intermediate")
    p.add_argument("--intermediate-bitrate", default="18M",
                   help="Bitrate for the all-intra intermediate")
    p.add_argument("--no-intermediate", action="store_true",
                   help="Skip the all-intra intermediate (NOT recommended; "
                        "copy-cuts on a long-GOP source will stutter)")
    p.add_argument("--tmpdir", default="",
                   help="Directory for scratch files (the all-intra "
                        "intermediate and per-segment temp files). Point this "
                        "at a fast drive with plenty of free space. Defaults "
                        "to alongside --output, then the system temp dir.")
    return p.parse_args()


def get_duration(ffprobe, path):
    r = subprocess.run(
        [ffprobe, "-v", "error",
         "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, check=True,
    )
    return float(r.stdout.strip() or "0")


def transcode_to_intermediate(args):
    """
    Re-encode the full input once to an all-intra (every-frame-a-keyframe)
    intermediate. This is the key to stutter-free output: because every frame
    is self-contained, later copy-cuts can land on ANY frame and still produce
    clean, independently-decodable segments — no missing reference frames, no
    freezing, and no non-monotonic DTS during concat.

    Returns the path to the intermediate file (caller is responsible for
    deleting it).
    """
    import os
    import tempfile

    scratch_dir = args.tmpdir or os.path.dirname(os.path.abspath(args.output)) or None
    fd, intermediate = tempfile.mkstemp(
        prefix="detect_cut_intra_", suffix=".mkv",
        dir=scratch_dir,
    )
    os.close(fd)

    cmd = [
        args.ffmpeg, "-nostdin", "-hide_banner", "-stats",
        "-i", args.input,
        "-c:v", args.intermediate_codec,
        "-b:v", args.intermediate_bitrate,
        "-g", "1",                 # all-intra: every frame is a keyframe
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",            # audio is untouched until the loudnorm step
        "-y", intermediate,
    ]
    print(f"[detect_cut] Transcoding to all-intra intermediate "
          f"({args.intermediate_codec} @ {args.intermediate_bitrate}, -g 1)…",
          flush=True)
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"[detect_cut] ERROR building intermediate: {result.stderr}", flush=True)
        try:
            os.remove(intermediate)
        except OSError:
            pass
        raise RuntimeError("Failed to build all-intra intermediate")
    print(f"[detect_cut] Intermediate ready → {intermediate}", flush=True)
    return intermediate


def detect_intervals(args, duration):
    """
    Run a single ffmpeg pass that:
      - optionally blacks out the ignore-region before freeze analysis
      - feeds the (masked) video into freezedetect
      - feeds the audio into silencedetect
    Returns (freeze_intervals, silence_intervals) as lists of (start, end) tuples.
    """
    vf_parts = []
    if args.ignore_region:
        x, y, w, h = args.ignore_region.split(":")
        # drawbox fills the webcam corner with black so freeze detection ignores it
        vf_parts.append(f"drawbox=x={x}:y={y}:w={w}:h={h}:color=black:t=fill")
    vf_parts.append(
        f"freezedetect=noise={args.freeze_noise}:duration={args.freeze_duration}"
    )
    vf_filter = ",".join(vf_parts)

    af_filter = (
        f"silencedetect=n={args.silence_threshold}dB:d={args.silence_duration}"
    )

    cmd = [
        args.ffmpeg, "-nostdin", "-hide_banner",
        "-i", args.input,
        "-vf", vf_filter,
        "-af", af_filter,
        "-f", "null", "-",
    ]
    print(f"[detect_cut] Running analysis pass…", flush=True)
    r = subprocess.run(cmd, capture_output=True, text=True)
    output = r.stderr  # ffmpeg writes filter output to stderr

    # Parse freeze intervals
    # If a freeze/silence reaches the end of file, ffmpeg may not emit a closing event.
    # In that case we close the interval at the video duration.
    freeze_starts = [float(m) for m in re.findall(r"freeze_start: (\S+)", output)]
    freeze_ends   = [float(m) for m in re.findall(r"freeze_end: (\S+)",   output)]
    # Pad missing ends with duration
    while len(freeze_ends) < len(freeze_starts):
        freeze_ends.append(duration)
    freeze_ivs = list(zip(freeze_starts, freeze_ends))

    # Parse silence intervals
    sil_starts = [float(m) for m in re.findall(r"silence_start: (\S+)", output)]
    sil_ends   = [float(m) for m in re.findall(r"silence_end: (\S+)",   output)]
    while len(sil_ends) < len(sil_starts):
        sil_ends.append(duration)
    silence_ivs = list(zip(sil_starts, sil_ends))

    print(f"[detect_cut] Freeze intervals found:   {len(freeze_ivs)}", flush=True)
    print(f"[detect_cut] Silence intervals found:  {len(silence_ivs)}", flush=True)
    return freeze_ivs, silence_ivs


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
    merged = [ivs[0]]
    for start, end in ivs[1:]:
        if start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def invert_intervals(cut_ivs, duration, buffer):
    """
    Given cut intervals, return the keep intervals (the inverse),
    expanding each keep segment outward by `buffer` seconds.
    """
    if not cut_ivs:
        return [(0.0, duration)]

    keep = []
    prev_end = 0.0
    for cut_start, cut_end in cut_ivs:
        seg_start = prev_end
        seg_end   = cut_start
        if seg_end > seg_start:
            keep.append((seg_start, seg_end))
        prev_end = cut_end

    if prev_end < duration:
        keep.append((prev_end, duration))

    if not keep:
        print("[detect_cut] WARNING: entire video would be cut — keeping everything.", flush=True)
        return [(0.0, duration)]

    # Apply buffer: expand each segment outward, clamp to [0, duration]
    if buffer > 0:
        buffered = []
        for s, e in keep:
            buffered.append((max(0.0, s - buffer), min(duration, e + buffer)))
        keep = merge_intervals(buffered)

    return keep


def build_select_filter(keep_ivs):
    """
    Build ffmpeg select/aselect filter expressions from keep intervals.
    Each kept segment is expressed as: between(t,start,end)
    """
    parts = [f"between(t,{s:.6f},{e:.6f})" for s, e in keep_ivs]
    expr = "+".join(parts)
    return expr


def cut_video(args, keep_ivs):
    """Extract keep segments and concat them. Avoids massive filter expressions."""
    import tempfile
    import os

    total_kept = sum(e - s for s, e in keep_ivs)
    print(f"[detect_cut] Keeping {len(keep_ivs)} segment(s), ~{total_kept:.1f}s of footage", flush=True)

    # DEBUG: Check for duplicate intervals
    if len(keep_ivs) != len(set(keep_ivs)):
        print(f"[detect_cut] WARNING: Duplicate intervals detected in keep_ivs!", flush=True)
        for i, iv in enumerate(keep_ivs):
            if keep_ivs.count(iv) > 1:
                print(f"[detect_cut]   Interval {iv} appears {keep_ivs.count(iv)} times", flush=True)

    # Create a temp directory for per-segment files (honors --tmpdir)
    tmpdir = tempfile.mkdtemp(prefix="detect_cut_", dir=(args.tmpdir or None))
    segment_files = []
    concat_list_path = os.path.join(tmpdir, "concat.txt")

    # Extract each segment to a separate file
    for i, (start, end) in enumerate(keep_ivs):
        segment_path = os.path.join(tmpdir, f"seg_{i:04d}.mkv")
        duration = end - start

        # -ss BEFORE -i = fast (keyframe) seek. On an all-intra source every
        # frame is a keyframe, so this is BOTH fast and frame-accurate — the
        # decode-then-seek penalty that made long inputs O(position) is gone.
        # -avoid_negative_ts make_zero resets each segment to start at t=0 so
        # the copy-concat that follows produces clean, monotonic timestamps.
        cmd = [
            args.ffmpeg, "-hide_banner",
            "-ss", f"{start:.6f}",
            "-t", f"{duration:.6f}",   # duration from seek point; unambiguous with input -ss
            "-i", args.input,
            "-c", "copy",  # lossless: the all-intra intermediate is the master
            "-avoid_negative_ts", "make_zero",
            "-y", segment_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            print(f"[detect_cut] ERROR extracting segment {i}: {result.stderr}", flush=True)
            raise RuntimeError(f"Failed to extract segment {i}")
        segment_files.append(segment_path)
        if (i + 1) % 20 == 0:
            print(f"[detect_cut] Extracted {i + 1}/{len(keep_ivs)} segments", flush=True)

    print(f"[detect_cut] All segments extracted. Concatenating…", flush=True)

    # Write concat list file
    with open(concat_list_path, "w") as f:
        for seg in segment_files:
            f.write(f"file '{seg}'\n")

    # DEBUG: Save concat list for inspection
    debug_concat_path = os.path.join(os.path.dirname(args.output), "concat_debug.txt")
    try:
        with open(concat_list_path, "r") as src, open(debug_concat_path, "w") as dst:
            dst.write(src.read())
        print(f"[detect_cut] Concat list saved to {debug_concat_path} for inspection", flush=True)
    except:
        pass

    # Concatenate all segments
    concat_cmd = [
        args.ffmpeg, "-hide_banner", "-stats",
        "-f", "concat",
        "-safe", "0",
        "-i", concat_list_path,
        "-c", "copy",
        "-y", args.output,
    ]
    print(f"[detect_cut] Running concat pass…", flush=True)
    subprocess.run(concat_cmd, check=True)

    # Clean up temp files
    for seg in segment_files:
        try:
            os.remove(seg)
        except:
            pass
    try:
        os.remove(concat_list_path)
        os.rmdir(tmpdir)
    except:
        pass


def main():
    import os

    args = parse_args()

    # Build an all-intra intermediate and run EVERYTHING (detection + cutting)
    # against it, so detection timestamps and copy-cut points share one timeline.
    intermediate = None
    if not args.no_intermediate:
        intermediate = transcode_to_intermediate(args)
        args.input = intermediate  # detect_intervals + cut_video both read args.input

    try:
        duration = get_duration(args.ffprobe, args.input)
        print(f"[detect_cut] Input duration: {duration:.2f}s", flush=True)

        freeze_ivs, silence_ivs = detect_intervals(args, duration)

        # Find segments that are BOTH frozen AND silent
        both_ivs = intersect_intervals(freeze_ivs, silence_ivs)
        both_ivs = merge_intervals(both_ivs)
        print(f"[detect_cut] Static+silent segments to cut: {len(both_ivs)}", flush=True)
        for s, e in both_ivs:
            print(f"[detect_cut]   cut {s:.2f}s – {e:.2f}s ({e-s:.2f}s)", flush=True)

        keep_ivs = invert_intervals(both_ivs, duration, args.buffer)
        print(f"[detect_cut] Keep segments after buffer expansion: {len(keep_ivs)}", flush=True)

        cut_video(args, keep_ivs)
        print(f"[detect_cut] Done → {args.output}", flush=True)
    finally:
        if intermediate:
            try:
                os.remove(intermediate)
                print(f"[detect_cut] Removed intermediate {intermediate}", flush=True)
            except OSError:
                pass


if __name__ == "__main__":
    main()
