#!/bin/bash
set -Eeuo pipefail
export LC_ALL=C


#####################################
# Persistent logging (session log)
#####################################
LOG_DIR="$HOME/logs/postsh"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/$(date +"%Y%m%d-%H%M%S")-post.log"
exec > >(tee -a "$LOG_FILE") 2>&1


TRACE="${TRACE:-0}"   # TRACE=1 to enable xtrace (slower)
if [ "$TRACE" = "1" ]; then
  set -x
fi


#####################################
# Globals / traps
#####################################
WORK_DIR=""
WATCHDOG_PID=""
PRESERVE_TEMP_ON_ERROR="${PRESERVE_TEMP_ON_ERROR:-1}"
filelist=""


on_error() {
  stop_watchdog || true
  echo "[!] Script failed at $(date). Full session log: $LOG_FILE" >&2
  if [ -n "${WORK_DIR:-}" ] && [ -d "${WORK_DIR:-}" ]; then
    echo "[i] Temp work dir: $WORK_DIR" >&2
  fi
}


cleanup() {
  local rc=$?
  stop_watchdog || true


  [ -n "${filelist:-}" ] && [ -f "${filelist:-}" ] && rm -f "$filelist" || true


  if [ -n "${WORK_DIR:-}" ] && [ -d "${WORK_DIR:-}" ]; then
    if [ "$rc" -eq 0 ]; then
      rm -rf "$WORK_DIR" || true
    else
      if [ "${PRESERVE_TEMP_ON_ERROR:-1}" = "1" ]; then
        echo "[i] Preserving temp files for debugging: $WORK_DIR" >&2
      else
        rm -rf "$WORK_DIR" || true
      fi
    fi
  fi
}
trap on_error ERR
trap cleanup EXIT


#####################################
# Config
#####################################
FPS="${FPS:-30}"


# Key architectural speed change:
# For multiple inputs, process each file with auto-editor first, then concat edited outputs.
MULTI_INPUT_MODE="${MULTI_INPUT_MODE:-split}"   # split | combined


# Step 2 (auto-editor) is the main/only video encode
# Adjust this to balance size/quality. 16M to 24M is a good range for 1080p gameplay captures.
INTERMEDIATE_VIDEO_BITRATE="${INTERMEDIATE_VIDEO_BITRATE:-18M}"


# Audio codec used in auto-editor outputs. flac is lossless and smaller than pcm.
# If you need extra speed and can tolerate double-AAC on audio, set INTERMEDIATE_AUDIO_CODEC=aac
INTERMEDIATE_AUDIO_CODEC="${INTERMEDIATE_AUDIO_CODEC:-flac}"


# Intermediate container extension. mkv works well with h264 + flac.
INTERMEDIATE_EXT="${INTERMEDIATE_EXT:-mkv}"     # mkv recommended for flac


# Final step behavior:
# copy = copy video, only normalize/re-encode audio (fastest, avoids second video encode)
# reencode = old behavior (slower, more artifact risk)
FINAL_VIDEO_MODE="${FINAL_VIDEO_MODE:-copy}"    # copy | reencode


# Only used if FINAL_VIDEO_MODE=reencode
FINAL_VCODEC="${FINAL_VCODEC:-libx264}"
FINAL_CRF="${FINAL_CRF:-18}"
FINAL_PRESET="${FINAL_PRESET:-medium}"
FINAL_PROFILE="${FINAL_PROFILE:-high}"
FINAL_PIX_FMT="${FINAL_PIX_FMT:-yuv420p}"


AUDIO_BITRATE="${AUDIO_BITRATE:-256k}"
AUDIO_SAMPLE_RATE="${AUDIO_SAMPLE_RATE:-48000}"
AUDIO_STREAM_INDEX="${AUDIO_STREAM_INDEX:-0}"   # used in final loudnorm pass
AUDIO_MODE="${AUDIO_MODE:-stereo}"              # stereo | mono_left | mono_right | mono_mix


VENV_DIR="${HOME}/.venvs/video-tools"


# Logging / debug knobs
FFMPEG_STATS_PERIOD="${FFMPEG_STATS_PERIOD:-5}"
WORK_PARENT_DIR="${WORK_PARENT_DIR:-}"
INTERMEDIATE_VCODEC="${INTERMEDIATE_VCODEC:-}"  # override autodetect (h264_videotoolbox|libx264)
WATCHDOG_INTERVAL="${WATCHDOG_INTERVAL:-30}"    # seconds
AE_PROGRESS_MODE="${AE_PROGRESS_MODE:-heartbeat}" # off | heartbeat | percent
FFMPEG_PROGRESS_LOG="${FFMPEG_PROGRESS_LOG:-1}"   # 1 = timestamped % logs for final pass
MIN_FREE_GB_WARN="${MIN_FREE_GB_WARN:-30}"

# Static+silence detection (detect_cut.py)
# Set EDIT_MODE=silence_only to use auto-editor (legacy), or static_silence (default)
EDIT_MODE="${EDIT_MODE:-static_silence}"          # static_silence | silence_only
SILENCE_THRESHOLD="${SILENCE_THRESHOLD:--45}"     # dB, e.g. -45
SILENCE_DURATION="${SILENCE_DURATION:-1.5}"       # seconds of silence required
FREEZE_NOISE="${FREEZE_NOISE:-0.1}"               # 0.0–1.0; lower = more sensitive
FREEZE_DURATION="${FREEZE_DURATION:-1.5}"         # seconds of freeze required
BUFFER_SECONDS="${BUFFER_SECONDS:-0.5}"           # padding around each kept segment
IGNORE_REGION="${IGNORE_REGION:-1780:950:300:300}"  # X:Y:W:H of webcam/overlay to ignore


#####################################
# Helpers
#####################################
die() { echo "Error: $*" >&2; exit 1; }
ts_now() { date '+%Y-%m-%d %H:%M:%S'; }


file_size_bytes() { stat -f%z "$1" 2>/dev/null || echo 0; }
file_mtime_epoch() { stat -f%m "$1" 2>/dev/null || echo 0; }


available_gb() {
  df -k "$1" 2>/dev/null | awk 'NR==2 { printf "%d\n", $4/1024/1024 }'
}


warn_if_low_space() {
  local path="$1"
  local avail
  avail="$(available_gb "$path" || echo 0)"
  if [ "${avail:-0}" -lt "$MIN_FREE_GB_WARN" ]; then
    echo "[!] Warning: only ~${avail} GiB free on volume containing: $path"
    echo "[!] Long runs can slow down substantially when free space gets low."
  fi
}


start_watchdog() {
  local step="$1"
  local target_file="$2"
  local interval="${3:-30}"


  stop_watchdog || true
  (
    while :; do
      sleep "$interval"
      if [ -f "$target_file" ]; then
        printf '[%s] [%s] HEARTBEAT size=%s bytes mtime=%s file=%s\n' \
          "$(ts_now)" "$step" "$(file_size_bytes "$target_file")" "$(file_mtime_epoch "$target_file")" "$target_file"
      else
        printf '[%s] [%s] HEARTBEAT file-not-created-yet %s\n' \
          "$(ts_now)" "$step" "$target_file"
      fi
    done
  ) &
  WATCHDOG_PID=$!
}


stop_watchdog() {
  if [ -n "${WATCHDOG_PID:-}" ]; then
    kill "$WATCHDOG_PID" 2>/dev/null || true
    wait "$WATCHDOG_PID" 2>/dev/null || true
    WATCHDOG_PID=""
  fi
}


log_disk_free_both() {
  local label="$1"
  echo "[i] Disk free (${label})"
  echo "[i] current_dir: $current_dir"
  df -h "$current_dir" || true
  if [ -n "${WORK_DIR:-}" ] && [ -d "${WORK_DIR:-}" ]; then
    echo "[i] WORK_DIR: $WORK_DIR"
    df -h "$WORK_DIR" || true
  fi
}


probe_duration_seconds() {
  local f="$1"
  local d
  d="$("$FFPROBE_BIN" -nostdin -hide_banner -v error \
      -show_entries format=duration \
      -of default=nw=1:nk=1 "$f" 2>/dev/null || true)"
  awk -v x="${d:-0}" 'BEGIN { if (x == "" || x == "N/A") print 0; else printf "%.3f\n", x+0 }'
}


seconds_to_ms_int() {
  local s="$1"
  awk -v x="${s:-0}" 'BEGIN { if (x == "" || x == "N/A") print 0; else printf "%d\n", (x * 1000) + 0.5 }'
}


hms_to_ms_int() {
  local t="$1"
  if [[ "$t" =~ ^([0-9]+):([0-9]+):([0-9]+)(\.([0-9]+))?$ ]]; then
    local h="${BASH_REMATCH[1]}"
    local m="${BASH_REMATCH[2]}"
    local s="${BASH_REMATCH[3]}"
    local frac="${BASH_REMATCH[5]:-0}"
    frac="${frac}000"
    frac="${frac:0:3}"
    echo $((10#$h * 3600000 + 10#$m * 60000 + 10#$s * 1000 + 10#$frac))
  else
    echo -1
  fi
}


timestamp_pipe() {
  local step="$1"
  while IFS= read -r line || [ -n "$line" ]; do
    printf '[%s] [%s] %s\n' "$(ts_now)" "$step" "$line"
  done
}


run_with_timestamped_output() {
  local step="$1"; shift
  local had_x=0
  case "$-" in *x*) had_x=1; set +x ;; esac
  "$@" 2>&1 | tr '\r' '\n' | timestamp_pipe "$step"
  local rc=$?
  [ "$had_x" -eq 1 ] && set -x
  return "$rc"
}


run_auto_editor_percent_logging() {
  # Optional. This is slower than heartbeat-only logging.
  local step="$1"; shift
  local had_x=0
  case "$-" in *x*) had_x=1; set +x ;; esac


  local line pct_raw pct_int last_pct=-1
  "$@" 2>&1 | tr '\r' '\n' | while IFS= read -r line || [ -n "$line" ]; do
    if [[ "$line" =~ ([0-9]{1,3}([.][0-9]+)?)% ]]; then
      pct_raw="${BASH_REMATCH[1]}"
      pct_int="${pct_raw%.*}"
      [ -z "$pct_int" ] && pct_int=0
      if [ "$pct_int" -gt "$last_pct" ]; then
        last_pct="$pct_int"
        printf '[%s] [%s] PROGRESS %s%% :: %s\n' "$(ts_now)" "$step" "$pct_raw" "$line"
      fi
    elif [[ "$line" =~ [Ee]rror|ERROR|Traceback|Exception|FAILED|Failed ]]; then
      printf '[%s] [%s] %s\n' "$(ts_now)" "$step" "$line"
    fi
  done


  local rc=$?
  [ "$had_x" -eq 1 ] && set -x
  return "$rc"
}


run_ffmpeg_with_time_progress() {
  local step="$1"
  local total_secs="$2"
  shift 2


  local had_x=0
  case "$-" in *x*) had_x=1; set +x ;; esac


  local total_ms
  total_ms="$(seconds_to_ms_int "$total_secs")"
  [ -z "$total_ms" ] && total_ms=0


  local line time_field encoded_ms pct last_pct
  last_pct=-1


  "$@" 2>&1 | tr '\r' '\n' | while IFS= read -r line || [ -n "$line" ]; do
    if [ "$total_ms" -gt 0 ] && [[ "$line" =~ time=([0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?) ]]; then
      time_field="${BASH_REMATCH[1]}"
      encoded_ms="$(hms_to_ms_int "$time_field")"
      if [ "$encoded_ms" -ge 0 ]; then
        pct=$(( encoded_ms * 100 / total_ms ))
        [ "$pct" -gt 100 ] && pct=100
        if [ "$pct" -gt "$last_pct" ]; then
          last_pct="$pct"
          printf '[%s] [%s] PROGRESS %d%% (encoded=%s, total=%.3fs)\n' \
            "$(ts_now)" "$step" "$pct" "$time_field" "$total_secs"
        fi
      fi
    elif [[ "$line" =~ [Ee]rror|ERROR|Invalid|failed|Failed ]]; then
      printf '[%s] [%s] %s\n' "$(ts_now)" "$step" "$line"
    fi
  done


  local rc=$?
  [ "$had_x" -eq 1 ] && set -x
  return "$rc"
}


#####################################
# ffmpeg / ffprobe checks
#####################################
if command -v ffmpeg >/dev/null 2>&1; then
  FFMPEG_BIN="$(command -v ffmpeg)"
else
  die "ffmpeg not found in PATH. Please install ffmpeg and re-run."
fi
echo "Using ffmpeg at: $FFMPEG_BIN"


if command -v ffprobe >/dev/null 2>&1; then
  FFPROBE_BIN="$(command -v ffprobe)"
else
  die "ffprobe not found in PATH. Please install ffprobe and re-run."
fi


"$FFMPEG_BIN" -nostdin -hide_banner -filters | awk '($2=="loudnorm"){found=1} END{exit found?0:1}' \
  || die "ffmpeg build lacks loudnorm filter."


# Pick encoder for auto-editor render (Step 2)
if [ -n "$INTERMEDIATE_VCODEC" ]; then
  echo "[i] Using INTERMEDIATE_VCODEC override: $INTERMEDIATE_VCODEC"
else
  if "$FFMPEG_BIN" -nostdin -hide_banner -hwaccels | grep -q "videotoolbox"; then
    INTERMEDIATE_VCODEC="h264_videotoolbox"
  else
    echo "[!] Warning: videotoolbox not available. Using libx264 for Step 2."
    INTERMEDIATE_VCODEC="libx264"
  fi
fi


# auto-editor path
if [ -x "$VENV_DIR/bin/auto-editor" ]; then
  AE="$VENV_DIR/bin/auto-editor"
elif command -v auto-editor >/dev/null 2>&1; then
  AE="$(command -v auto-editor)"
else
  echo "[!] auto-editor not found. Step 2 will fail unless you install it." >&2
  AE="auto-editor"
fi


#####################################
# Args & validation
#####################################
if [ $# -lt 1 ]; then
  echo "Usage: $0 inputfile1 [inputfile2 ...]"
  echo "Env knobs:"
  echo "  MULTI_INPUT_MODE=split|combined"
  echo "  INTERMEDIATE_VCODEC=h264_videotoolbox|libx264"
  echo "  INTERMEDIATE_VIDEO_BITRATE=18M"
  echo "  INTERMEDIATE_AUDIO_CODEC=flac|aac|pcm_s16le"
  echo "  INTERMEDIATE_EXT=mkv"
  echo "  FINAL_VIDEO_MODE=copy|reencode"
  echo "  FINAL_PRESET=medium|slow|fast      (reencode mode only)"
  echo "  AE_PROGRESS_MODE=off|heartbeat|percent"
  echo "  FFMPEG_PROGRESS_LOG=1|0"
  echo "  WORK_PARENT_DIR=/path/to/large/drive"
  echo "  WATCHDOG_INTERVAL=30"
  exit 1
fi
for f in "$@"; do [ -f "$f" ] || die "Input not found: $f"; done


if [ "$INTERMEDIATE_EXT" = "mp4" ] && [ "$INTERMEDIATE_AUDIO_CODEC" = "flac" ]; then
  die "INTERMEDIATE_EXT=mp4 with INTERMEDIATE_AUDIO_CODEC=flac is a bad combo. Use mkv or change audio codec."
fi


#####################################
# Main paths
#####################################
current_dir="$(pwd)"
# Final container extension. mp4 (h264 + aac) is the most portable / upload-ready.
FINAL_EXT="${FINAL_EXT:-mp4}"
# Name the output after the (first) input file: "<name>_Edit.<ext>", written
# beside that input. Override with FINAL_OUTPUT=/path/to/file.mp4 if desired.
first_input="$1"
input_dir="$(cd "$(dirname "$first_input")" && pwd)"
input_stem="$(basename "$first_input")"
input_stem="${input_stem%.*}"
final_output="${FINAL_OUTPUT:-${input_dir}/${input_stem}_Edit.${FINAL_EXT}}"


if [ -z "${WORK_PARENT_DIR:-}" ]; then
  WORK_PARENT_DIR="$current_dir"
fi
mkdir -p "$WORK_PARENT_DIR" || die "Failed to create WORK_PARENT_DIR: $WORK_PARENT_DIR"
WORK_DIR="$(mktemp -d "${WORK_PARENT_DIR%/}/postsh.XXXXXX")" || die "Failed to create temp work dir"


edited_parts_dir="${WORK_DIR}/edited_parts"
mkdir -p "$edited_parts_dir"


#####################################
# System context (for logs)
#####################################
echo "=== System context ($(date)) ==="
uname -a || true
sw_vers 2>/dev/null || true
"$FFMPEG_BIN" -nostdin -version | head -n 3 || true
command -v "$AE" >/dev/null 2>&1 && "$AE" --version || echo "[i] auto-editor not executable yet."
echo "Locked pipeline FPS (CFR): $FPS"
echo "Multi-input mode: $MULTI_INPUT_MODE"
echo "Audio stream index (final pass): $AUDIO_STREAM_INDEX"
echo "Audio mode: $AUDIO_MODE"
echo "Audio sample rate: $AUDIO_SAMPLE_RATE"
echo "Intermediate video codec: $INTERMEDIATE_VCODEC"
echo "Intermediate video bitrate: $INTERMEDIATE_VIDEO_BITRATE"
echo "Intermediate audio codec: $INTERMEDIATE_AUDIO_CODEC"
echo "Intermediate extension: $INTERMEDIATE_EXT"
echo "Final video mode: $FINAL_VIDEO_MODE"
echo "Final preset (reencode mode): $FINAL_PRESET"
echo "AE progress mode: $AE_PROGRESS_MODE"
echo "FFmpeg progress log: $FFMPEG_PROGRESS_LOG"
echo "Edit mode: $EDIT_MODE"
echo "Silence threshold: ${SILENCE_THRESHOLD}dB  duration: ${SILENCE_DURATION}s"
echo "Freeze noise: $FREEZE_NOISE  duration: ${FREEZE_DURATION}s"
echo "Buffer: ${BUFFER_SECONDS}s  Ignore region: ${IGNORE_REGION:-none}"
echo "Temp work dir: $WORK_DIR"
echo "==============================="
log_disk_free_both "startup"
warn_if_low_space "$current_dir"


#####################################
# Pre-audio filter (channel handling)
#####################################
PRE_AUDIO_FILTER=""
case "$AUDIO_MODE" in
  stereo) PRE_AUDIO_FILTER="" ;;
  mono_left) PRE_AUDIO_FILTER="pan=mono|c0=FL" ;;
  mono_right) PRE_AUDIO_FILTER="pan=mono|c0=FR" ;;
  mono_mix) PRE_AUDIO_FILTER="pan=mono|c0=0.5*FL+0.5*FR" ;;
  *) die "Unknown AUDIO_MODE: $AUDIO_MODE (use stereo|mono_left|mono_right|mono_mix)" ;;
esac


#####################################
# Auto-edit one file helper
#####################################
auto_edit_one() {
  local in_file="$1"
  local out_file="$2"
  local step_name="$3"

  local dur
  dur="$(probe_duration_seconds "$in_file")"

  local start_s=$SECONDS

  if [ "$EDIT_MODE" = "static_silence" ]; then
    echo "####### ${step_name}: detect_cut.py (static+silence) on $(basename "$in_file")"
    echo "[i] ${step_name} input duration (s): $dur"
    if [ "$AE_PROGRESS_MODE" = "heartbeat" ]; then
      start_watchdog "$step_name" "$out_file" "$WATCHDOG_INTERVAL"
    fi

    local detect_args=(
      --output "$out_file"
      --silence-threshold "$SILENCE_THRESHOLD"
      --silence-duration  "$SILENCE_DURATION"
      --freeze-noise      "$FREEZE_NOISE"
      --freeze-duration   "$FREEZE_DURATION"
      --buffer            "$BUFFER_SECONDS"
      --ffmpeg            "$FFMPEG_BIN"
      --ffprobe           "$FFPROBE_BIN"
      --intermediate-codec   "$INTERMEDIATE_VCODEC"
      --intermediate-bitrate "$INTERMEDIATE_VIDEO_BITRATE"
      --tmpdir            "$WORK_DIR"
    )
    if [ -n "${IGNORE_REGION:-}" ]; then
      detect_args+=(--ignore-region "$IGNORE_REGION")
    fi

    python3 "$(dirname "$0")/detect_cut.py" "$in_file" "${detect_args[@]}"

  else
    # Legacy silence-only mode via auto-editor
    echo "####### ${step_name}: auto-editor (silence only) on $(basename "$in_file")"
    echo "[i] ${step_name} input duration (s): $dur"
    if [ "$AE_PROGRESS_MODE" = "heartbeat" ]; then
      start_watchdog "$step_name" "$out_file" "$WATCHDOG_INTERVAL"
    fi

    if [ "$AE_PROGRESS_MODE" = "percent" ]; then
      run_auto_editor_percent_logging "$step_name" \
        "$AE" "$in_file" \
          --margin 0.3s,0.8sec \
          --edit audio:-45dB \
          --no-open \
          --frame-rate "$FPS" \
          --video-codec "$INTERMEDIATE_VCODEC" \
          --video-bitrate "$INTERMEDIATE_VIDEO_BITRATE" \
          --audio-codec "$INTERMEDIATE_AUDIO_CODEC" \
          -o "$out_file"
    else
      "$AE" "$in_file" \
        --margin 0.3s,0.8sec \
        --edit audio:-45dB \
        --no-open \
        --frame-rate "$FPS" \
        --video-codec "$INTERMEDIATE_VCODEC" \
        --video-bitrate "$INTERMEDIATE_VIDEO_BITRATE" \
        --audio-codec "$INTERMEDIATE_AUDIO_CODEC" \
        -o "$out_file"
    fi
  fi

  stop_watchdog
  echo "[i] ${step_name} duration: $((SECONDS - start_s))s"
}


#####################################
# Step 1 + Step 2: Build edited video
# (fast path for multiple files: split, auto-edit each separately, then concat edited outputs)
#####################################
edited_combined=""


if [ $# -eq 1 ]; then
  edited_combined="${edited_parts_dir}/part00.${INTERMEDIATE_EXT}"
  log_disk_free_both "before step 2"
  warn_if_low_space "$current_dir"
  auto_edit_one "$1" "$edited_combined" "STEP2:auto-editor[1/1]"


elif [ "$MULTI_INPUT_MODE" = "split" ]; then
  log_disk_free_both "before split auto-editor passes"
  warn_if_low_space "$current_dir"


  idx=0
  for in_file in "$@"; do
    out_part="$(printf "%s/part%02d.%s" "$edited_parts_dir" "$idx" "$INTERMEDIATE_EXT")"
    auto_edit_one "$in_file" "$out_part" "STEP2:auto-editor[$((idx+1))/$#]"
    idx=$((idx+1))
  done


  echo "####### STEP2.5: Concatenating edited parts with stream copy..."
  filelist="${WORK_DIR}/concat-edited-list.txt"
  : > "$filelist"
  for part in "${edited_parts_dir}"/part*."${INTERMEDIATE_EXT}"; do
    printf "file '%s'\n" "$part" >> "$filelist"
  done


  edited_combined="${WORK_DIR}/edited_combined.${INTERMEDIATE_EXT}"
  step_concat_edited_start=$SECONDS
  run_with_timestamped_output "STEP2.5:concat-edited" \
    "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" \
      -f concat -safe 0 -i "$filelist" -c copy "$edited_combined"
  echo "[i] Edited concat duration: $((SECONDS - step_concat_edited_start))s"


else
  # Legacy mode if user wants exact old behavior
  echo "####### MULTI_INPUT_MODE=combined: Concatenating raw inputs first (legacy slower path)..."
  filelist="${WORK_DIR}/concat-raw-list.txt"
  : > "$filelist"
  for f in "$@"; do
    printf "file '%s'\n" "$(cd "$(dirname "$f")" && pwd)/$(basename "$f")" >> "$filelist"
  done


  raw_combined="${WORK_DIR}/raw_combined.mkv"
  step_concat_raw_start=$SECONDS
  run_with_timestamped_output "STEP1:concat-raw" \
    "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" \
      -f concat -safe 0 -i "$filelist" -c copy "$raw_combined"
  echo "[i] Raw concat duration: $((SECONDS - step_concat_raw_start))s"


  edited_combined="${WORK_DIR}/edited_combined.${INTERMEDIATE_EXT}"
  auto_edit_one "$raw_combined" "$edited_combined" "STEP2:auto-editor[combined]"
  rm -f "$raw_combined" || true
fi


echo "####### Audio streams in edited combined file:"
"$FFPROBE_BIN" -nostdin -hide_banner -v error \
  -show_entries stream=index,codec_type,codec_name,channels,channel_layout:stream_tags=language,title \
  -of default=nw=1 "$edited_combined" \
  | awk '/^index=|^codec_type=|^codec_name=|^channels=|^channel_layout=|^TAG:language=|^TAG:title=/{print}' || true


#####################################
# Step 3: Measure loudness (audio-only)
#####################################
echo "####### Step 3: Extracting loudness normalization values..."
log_file="$LOG_DIR/$(date +"%Y%m%d-%H%M%S")-loudnorm.txt"
FILTER_MEASURE_CORE='loudnorm=I=-16:TP=-1.5:LRA=11:print_format=summary'


if [ -n "$PRE_AUDIO_FILTER" ]; then
  FILTER_MEASURE="${PRE_AUDIO_FILTER},${FILTER_MEASURE_CORE}"
else
  FILTER_MEASURE="$FILTER_MEASURE_CORE"
fi


step3_start=$SECONDS
"$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" -i "$edited_combined" \
  -map 0:a:${AUDIO_STREAM_INDEX}? -vn -sn -dn \
  -af "$FILTER_MEASURE" -f null - 2>&1 \
  | tr '\r' '\n' \
  | tee "$log_file" \
  | timestamp_pipe "STEP3:loudnorm-measure"
echo "[i] Step 3 duration: $((SECONDS - step3_start))s"


set +e
read -r measured_I measured_TP measured_LRA measured_thresh offset < <(
  awk '
    /^Input Integrated:/ { I=$3 }
    /^Input True Peak:/  { TP=$4 }
    /^Input LRA:/        { LRA=$3 }
    /^Input Threshold:/  { TH=$3 }
    /^Target Offset:/    { OFF=$3 }
    END {
      if (I=="" || TP=="" || LRA=="" || TH=="" || OFF=="") exit 1;
      print I, TP, LRA, TH, OFF;
    }
  ' "$log_file"
)
parse_rc=$?
set -e


is_bad_val() { case "$1" in -inf|inf|+inf|nan|NaN|NAN) return 0 ;; *) return 1 ;; esac; }


if [ $parse_rc -ne 0 ] || is_bad_val "$measured_I" || is_bad_val "$measured_TP" \
   || is_bad_val "$measured_LRA" || is_bad_val "$measured_thresh" || is_bad_val "$offset"; then
  echo "[!] Measured values missing or invalid. Falling back to one-pass loudnorm."
  USE_ONE_PASS=1
else
  USE_ONE_PASS=0
  echo "Measured I: $measured_I"
  echo "Measured TP: $measured_TP"
  echo "Measured LRA: $measured_LRA"
  echo "Measured Threshold: $measured_thresh"
  echo "Offset: $offset"
fi


#####################################
# Step 4: Final output (copy video by default)
#####################################
echo "####### Step 4: Final output (audio loudnorm + AAC, video ${FINAL_VIDEO_MODE})..."
log_disk_free_both "before step 4"
warn_if_low_space "$current_dir"


if [ "$USE_ONE_PASS" = 1 ]; then
  LOUD_APPLY_CORE='loudnorm=I=-16:TP=-1.5:LRA=11'
else
  LOUD_APPLY_CORE="loudnorm=I=-16:TP=-1.5:LRA=11:measured_I=$measured_I:measured_TP=$measured_TP:measured_LRA=$measured_LRA:measured_thresh=$measured_thresh:offset=$offset"
fi


if [ -n "$PRE_AUDIO_FILTER" ]; then
  FILTER_APPLY="${PRE_AUDIO_FILTER},${LOUD_APPLY_CORE}"
else
  FILTER_APPLY="$LOUD_APPLY_CORE"
fi


step4_input_duration="$(probe_duration_seconds "$edited_combined")"
echo "[i] Step 4 input duration (s): $step4_input_duration"


step4_start=$SECONDS
start_watchdog "STEP4:final-output" "$final_output" "$WATCHDOG_INTERVAL"


if [ "$FINAL_VIDEO_MODE" = "copy" ]; then
  if [ "$FFMPEG_PROGRESS_LOG" = "1" ]; then
    if [ "$AUDIO_MODE" = "stereo" ]; then
      run_ffmpeg_with_time_progress "STEP4:final-output" "$step4_input_duration" \
        "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" -i "$edited_combined" \
          -map 0:v:0 -map 0:a:${AUDIO_STREAM_INDEX}? \
          -c:v copy \
          -af "$FILTER_APPLY" \
          -c:a aac -b:a "$AUDIO_BITRATE" -ar "$AUDIO_SAMPLE_RATE" \
          "$final_output"
    else
      run_ffmpeg_with_time_progress "STEP4:final-output" "$step4_input_duration" \
        "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" -i "$edited_combined" \
          -map 0:v:0 -map 0:a:${AUDIO_STREAM_INDEX}? \
          -c:v copy \
          -af "$FILTER_APPLY" \
          -c:a aac -b:a "$AUDIO_BITRATE" -ar "$AUDIO_SAMPLE_RATE" -ac 1 \
          "$final_output"
    fi
  else
    if [ "$AUDIO_MODE" = "stereo" ]; then
      "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" -i "$edited_combined" \
        -map 0:v:0 -map 0:a:${AUDIO_STREAM_INDEX}? \
        -c:v copy \
        -af "$FILTER_APPLY" \
        -c:a aac -b:a "$AUDIO_BITRATE" -ar "$AUDIO_SAMPLE_RATE" \
        "$final_output"
    else
      "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" -i "$edited_combined" \
        -map 0:v:0 -map 0:a:${AUDIO_STREAM_INDEX}? \
        -c:v copy \
        -af "$FILTER_APPLY" \
        -c:a aac -b:a "$AUDIO_BITRATE" -ar "$AUDIO_SAMPLE_RATE" -ac 1 \
        "$final_output"
    fi
  fi


else
  # fallback legacy re-encode
  if [ "$FFMPEG_PROGRESS_LOG" = "1" ]; then
    if [ "$AUDIO_MODE" = "stereo" ]; then
      run_ffmpeg_with_time_progress "STEP4:final-output" "$step4_input_duration" \
        "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" -i "$edited_combined" \
          -map 0:v:0 -map 0:a:${AUDIO_STREAM_INDEX}? \
          -fps_mode cfr -r "$FPS" \
          -c:v "$FINAL_VCODEC" -crf "$FINAL_CRF" -preset "$FINAL_PRESET" -profile:v "$FINAL_PROFILE" -pix_fmt "$FINAL_PIX_FMT" \
          -af "$FILTER_APPLY" \
          -c:a aac -b:a "$AUDIO_BITRATE" -ar "$AUDIO_SAMPLE_RATE" \
          "$final_output"
    else
      run_ffmpeg_with_time_progress "STEP4:final-output" "$step4_input_duration" \
        "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" -i "$edited_combined" \
          -map 0:v:0 -map 0:a:${AUDIO_STREAM_INDEX}? \
          -fps_mode cfr -r "$FPS" \
          -c:v "$FINAL_VCODEC" -crf "$FINAL_CRF" -preset "$FINAL_PRESET" -profile:v "$FINAL_PROFILE" -pix_fmt "$FINAL_PIX_FMT" \
          -af "$FILTER_APPLY" \
          -c:a aac -b:a "$AUDIO_BITRATE" -ar "$AUDIO_SAMPLE_RATE" -ac 1 \
          "$final_output"
    fi
  else
    if [ "$AUDIO_MODE" = "stereo" ]; then
      "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" -i "$edited_combined" \
        -map 0:v:0 -map 0:a:${AUDIO_STREAM_INDEX}? \
        -fps_mode cfr -r "$FPS" \
        -c:v "$FINAL_VCODEC" -crf "$FINAL_CRF" -preset "$FINAL_PRESET" -profile:v "$FINAL_PROFILE" -pix_fmt "$FINAL_PIX_FMT" \
        -af "$FILTER_APPLY" \
        -c:a aac -b:a "$AUDIO_BITRATE" -ar "$AUDIO_SAMPLE_RATE" \
        "$final_output"
    else
      "$FFMPEG_BIN" -y -nostdin -hide_banner -stats -stats_period "$FFMPEG_STATS_PERIOD" -i "$edited_combined" \
        -map 0:v:0 -map 0:a:${AUDIO_STREAM_INDEX}? \
        -fps_mode cfr -r "$FPS" \
        -c:v "$FINAL_VCODEC" -crf "$FINAL_CRF" -preset "$FINAL_PRESET" -profile:v "$FINAL_PROFILE" -pix_fmt "$FINAL_PIX_FMT" \
        -af "$FILTER_APPLY" \
        -c:a aac -b:a "$AUDIO_BITRATE" -ar "$AUDIO_SAMPLE_RATE" -ac 1 \
        "$final_output"
    fi
  fi
fi


stop_watchdog
echo "[i] Step 4 duration: $((SECONDS - step4_start))s"


echo "Processing complete. Final file saved as: $final_output"
echo "Log saved to: $LOG_FILE"
