#!/bin/bash

set -Eeuo pipefail

INPUT="${1:-}"
CLIP_LENGTH="${2:-90}"
EXCLUDE_THEME="${3:-1}"
EXCLUDE_CREDITS="${4:-1}"
VERTICAL_RENDER="${5:-1}"
OUTPUT_WIDTH="${6:-1080}"
OUTPUT_HEIGHT="${7:-1920}"

BASE="${CARTOON_CLIPPER_BASE:-/mnt/user/Cartoon-Clipper}"
SCRIPTS="${CARTOON_CLIPPER_SCRIPTS:-$BASE/Scripts}"
REF="$BASE/theme-reference.wav"
STATUS_DIR="$BASE/Status"
ENCODING_PRESET="${CARTOON_CLIPPER_PRESET:-medium}"
ENCODING_CRF="${CARTOON_CLIPPER_CRF:-20}"
THEME_GUARD_SECONDS="${CARTOON_CLIPPER_THEME_GUARD_SECONDS:-0.15}"
OPENING_MODE="${CARTOON_CLIPPER_OPENING_MODE:-}"
OPENING_START="${CARTOON_CLIPPER_OPENING_START:-}"
OPENING_END="${CARTOON_CLIPPER_OPENING_END:-}"
CREDITS_MODE="${CARTOON_CLIPPER_CREDITS_MODE:-}"
CREDITS_MANUAL_START="${CARTOON_CLIPPER_CREDITS_START:-}"
CREDITS_FINAL_DURATION="${CARTOON_CLIPPER_CREDITS_FINAL_DURATION:-}"
PROFILE_NAME="${CARTOON_CLIPPER_PROFILE_NAME:-}"

if [ -z "$INPUT" ] || [ ! -f "$INPUT" ]; then
  echo "Usage: $0 /path/to/episode.mp4 [clip_length_seconds] [exclude_theme:0|1] [exclude_credits:0|1] [vertical_render:0|1] [output_width] [output_height]"
  exit 1
fi

if ! [[ "$CLIP_LENGTH" =~ ^[0-9]+$ ]] || [ "$CLIP_LENGTH" -lt 10 ] || [ "$CLIP_LENGTH" -gt 3600 ]; then
  echo "Clip length must be a whole number from 10 to 3600 seconds."
  exit 1
fi

case "$EXCLUDE_THEME" in 0|1) ;; *) echo "exclude_theme must be 0 or 1."; exit 1 ;; esac
case "$EXCLUDE_CREDITS" in 0|1) ;; *) echo "exclude_credits must be 0 or 1."; exit 1 ;; esac
case "$VERTICAL_RENDER" in 0|1) ;; *) echo "vertical_render must be 0 or 1."; exit 1 ;; esac

if [ -z "$OPENING_MODE" ]; then
  [ "$EXCLUDE_THEME" = "1" ] && OPENING_MODE=automatic || OPENING_MODE=disabled
fi
if [ -z "$CREDITS_MODE" ]; then
  [ "$EXCLUDE_CREDITS" = "1" ] && CREDITS_MODE=automatic || CREDITS_MODE=disabled
fi
case "$OPENING_MODE" in automatic|manual|disabled) ;; *) echo "opening_mode must be automatic, manual, or disabled."; exit 1 ;; esac
case "$CREDITS_MODE" in automatic|manual_start|final_duration|disabled) ;; *) echo "credits_mode must be automatic, manual_start, final_duration, or disabled."; exit 1 ;; esac

for dimension in "$OUTPUT_WIDTH" "$OUTPUT_HEIGHT"; do
  if ! [[ "$dimension" =~ ^[0-9]+$ ]] || [ "$dimension" -lt 240 ] || [ "$dimension" -gt 7680 ] || [ $((dimension % 2)) -ne 0 ]; then
    echo "Output dimensions must be even whole numbers from 240 to 7680."
    exit 1
  fi
done

if ! [[ "$ENCODING_CRF" =~ ^[0-9]+$ ]] || [ "$ENCODING_CRF" -lt 0 ] || [ "$ENCODING_CRF" -gt 51 ]; then
  echo "CARTOON_CLIPPER_CRF must be a whole number from 0 to 51."
  exit 1
fi

BASENAME="$(basename "$INPUT")"
NAME="${BASENAME%.*}"
if [ -z "$NAME" ] || [ "$NAME" = "." ] || [ "$NAME" = ".." ]; then
  echo "The episode filename has no safe base name."
  exit 1
fi

OUTPUT_NAME="${CARTOON_CLIPPER_OUTPUT_NAME:-$NAME}"
STATUS_NAME="${CARTOON_CLIPPER_STATUS_NAME:-$BASENAME}"
if [[ "$OUTPUT_NAME" == */* || "$STATUS_NAME" == */* || "$OUTPUT_NAME" == "." || "$OUTPUT_NAME" == ".." ]]; then
  echo "Invalid output or status name." >&2
  exit 1
fi
OUTDIR="$BASE/Output/$OUTPUT_NAME"
JOB_ROOT="$BASE/tmp/jobs/${NAME}.$(date +%s).$$"
STAGED_OUTPUT="$JOB_ROOT/output"
ANALYSIS_DIR="$JOB_ROOT/analysis"
STATUS_FILE="$STATUS_DIR/$STATUS_NAME.status"
PROVENANCE_TOOL="$SCRIPTS/record-provenance.py"
SOURCE_DIGEST=""
if [ ! -f "$PROVENANCE_TOOL" ]; then
  echo "The provenance verifier is unavailable; no output was changed." >&2
  exit 1
fi
SOURCE_DIGEST="$(python3 "$PROVENANCE_TOOL" hash "$BASE" "$INPUT")" || {
  echo "Input must be a regular, non-symlink file under Input; no output was changed." >&2
  exit 1
}
LAST_STAGE="Preparing episode"
LAST_PROGRESS=3

mkdir -p "$STAGED_OUTPUT" "$ANALYSIS_DIR" "$STATUS_DIR"

write_status() {
  local state="$1"
  local stage="$2"
  local progress="$3"
  local message="${4:-}"
  local temporary="$STATUS_FILE.tmp.$$"

  {
    printf 'state=%s\n' "$state"
    printf 'stage=%s\n' "$stage"
    printf 'progress=%s\n' "$progress"
    printf 'updated=%s\n' "$(date +%s)"
    printf 'message=%s\n' "$message"
  } > "$temporary"
  mv -f -- "$temporary" "$STATUS_FILE"
}

write_review_status() {
  local reason="$1"
  local temporary="$STATUS_FILE.tmp.$$"
  {
    printf 'state=review\n'
    printf 'stage=Trim timing needs review\n'
    printf 'progress=45\n'
    printf 'updated=%s\n' "$(date +%s)"
    printf 'message=%s\n' "$reason"
    printf 'review_reason=%s\n' "$reason"
    printf 'suggested_opening_start=%s\n' "$THEME_START"
    printf 'suggested_opening_end=%s\n' "$THEME_END"
    printf 'suggested_credits_start=%s\n' "$CREDITS_START"
    printf 'profile_name=%s\n' "$PROFILE_NAME"
  } > "$temporary"
  mv -f -- "$temporary" "$STATUS_FILE"
}

set_stage() {
  LAST_STAGE="$1"
  LAST_PROGRESS="$2"
  write_status processing "$LAST_STAGE" "$LAST_PROGRESS" "${3:-}"
}

cleanup() {
  rm -rf -- "$JOB_ROOT"
}

fail() {
  local message="$1"
  trap - ERR
  write_status failed "$LAST_STAGE" "$LAST_PROGRESS" "$message"
  echo "$message" >&2
  exit 1
}

unexpected_error() {
  local code=$?
  trap - ERR
  local message="Processing command failed with exit code $code. Existing output was left unchanged."
  write_status failed "$LAST_STAGE" "$LAST_PROGRESS" "$message"
  echo "$message" >&2
  exit "$code"
}

trap cleanup EXIT
trap unexpected_error ERR

have_local_ffmpeg() {
  command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1
}

require_media_tools() {
  if have_local_ffmpeg; then
    return
  fi
  command -v docker >/dev/null 2>&1 || fail "FFmpeg and ffprobe are not installed."
}

is_number() {
  awk -v value="$1" 'BEGIN {exit !(value ~ /^[0-9]+([.][0-9]+)?$/)}'
}

float_greater() {
  awk -v left="$1" -v right="$2" 'BEGIN {exit !(left > right)}'
}

probe_source() {
  local entries="$1"
  local stream_selector="${2:-}"
  local -a selector=()
  [ -z "$stream_selector" ] || selector=( -select_streams "$stream_selector" )
  if have_local_ffmpeg; then
    ffprobe -v error "${selector[@]}" -show_entries "$entries" -of default=noprint_wrappers=1:nokey=1 "$INPUT"
  else
    docker run --rm --entrypoint ffprobe \
      -v "$(dirname "$INPUT"):/input:ro" \
      lscr.io/linuxserver/ffmpeg:latest \
      -v error "${selector[@]}" -show_entries "$entries" -of default=noprint_wrappers=1:nokey=1 "/input/$BASENAME"
  fi
}

probe_output() {
  local file="$1"
  local entries="$2"
  local stream_selector="${3:-}"
  local -a selector=()
  [ -z "$stream_selector" ] || selector=( -select_streams "$stream_selector" )
  if have_local_ffmpeg; then
    ffprobe -v error "${selector[@]}" -show_entries "$entries" -of default=noprint_wrappers=1:nokey=1 "$file"
  else
    docker run --rm --entrypoint ffprobe \
      -v "$(dirname "$file"):/output:ro" \
      lscr.io/linuxserver/ffmpeg:latest \
      -v error "${selector[@]}" -show_entries "$entries" -of default=noprint_wrappers=1:nokey=1 "/output/$(basename "$file")"
  fi
}

extract_audio() {
  if have_local_ffmpeg; then
    ffmpeg -y -hide_banner -loglevel error \
      -fflags +genpts+discardcorrupt -err_detect ignore_err \
      -i "$INPUT" -vn -ac 1 -ar 16000 -c:a pcm_s16le "$ANALYSIS_DIR/episode.wav"
    return
  fi
  docker run --rm \
    -v "$(dirname "$INPUT"):/input:ro" \
    -v "$ANALYSIS_DIR:/work" \
    lscr.io/linuxserver/ffmpeg:latest \
    -y -hide_banner -loglevel error \
    -fflags +genpts+discardcorrupt -err_detect ignore_err \
    -i "/input/$BASENAME" -vn -ac 1 -ar 16000 -c:a pcm_s16le /work/episode.wav
}

detect_theme() {
  if command -v python3 >/dev/null 2>&1 && python3 -c 'import numpy, scipy' >/dev/null 2>&1; then
    python3 "$SCRIPTS/find-theme.py" "$REF" "$ANALYSIS_DIR/episode.wav"
    return
  fi
  command -v docker >/dev/null 2>&1 || fail "Python, NumPy, and SciPy are required for theme detection."
  docker run --rm \
    -v "$BASE:/work" \
    -v "$SCRIPTS:/scripts:ro" \
    python:3.12-slim \
    sh -c 'pip install --quiet --no-cache-dir numpy scipy >/dev/null 2>&1 && python /scripts/find-theme.py /work/theme-reference.wav "$1"' \
    cartoon-clipper "/work/tmp/jobs/$(basename "$JOB_ROOT")/analysis/episode.wav"
}

render_clip() {
  local start="$1"
  local duration="$2"
  local output="$3"
  local filter
  local video_filter
  local -a map_options=( -map "[video]" )
  local -a audio_options=()

  if [ "$VERTICAL_RENDER" = "1" ]; then
    video_filter="[0:v:0]split=2[background][foreground];[background]scale=${OUTPUT_WIDTH}:${OUTPUT_HEIGHT}:force_original_aspect_ratio=increase,crop=${OUTPUT_WIDTH}:${OUTPUT_HEIGHT},boxblur=20:1[blurred];[foreground]scale=${OUTPUT_WIDTH}:${OUTPUT_HEIGHT}:force_original_aspect_ratio=decrease[content];[blurred][content]overlay=(W-w)/2:(H-h)/2:shortest=1,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[video]"
  else
    video_filter="[0:v:0]scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[video]"
  fi

  filter="$video_filter"
  if [ "$SOURCE_HAS_AUDIO" = "1" ]; then
    filter="${filter};[0:a:0]aresample=async=1000:first_pts=0,asetpts=PTS-STARTPTS[audio]"
    map_options+=( -map "[audio]" )
    audio_options=( -c:a aac -b:a 160k )
  fi

  if have_local_ffmpeg; then
    ffmpeg -y -hide_banner -loglevel error \
      -ss "$start" -fflags +genpts+discardcorrupt -err_detect ignore_err -i "$INPUT" \
      -filter_complex "$filter" "${map_options[@]}" -sn -dn \
      -c:v libx264 -preset "$ENCODING_PRESET" -crf "$ENCODING_CRF" -pix_fmt yuv420p \
      "${audio_options[@]}" -movflags +faststart -avoid_negative_ts make_zero -max_muxing_queue_size 2048 \
      -t "$duration" "$output"
    return
  fi

  docker run --rm \
    -v "$(dirname "$INPUT"):/input:ro" \
    -v "$STAGED_OUTPUT:/output" \
    lscr.io/linuxserver/ffmpeg:latest \
    -y -hide_banner -loglevel error \
    -ss "$start" -fflags +genpts+discardcorrupt -err_detect ignore_err -i "/input/$BASENAME" \
    -filter_complex "$filter" "${map_options[@]}" -sn -dn \
    -c:v libx264 -preset "$ENCODING_PRESET" -crf "$ENCODING_CRF" -pix_fmt yuv420p \
    "${audio_options[@]}" -movflags +faststart -avoid_negative_ts make_zero -max_muxing_queue_size 2048 \
    -t "$duration" "/output/$(basename "$output")"
}

decode_first_frame() {
  local file="$1"
  local -a audio_map=()
  [ "$SOURCE_HAS_AUDIO" = "1" ] && audio_map=( -map 0:a:0 )
  if have_local_ffmpeg; then
    ffmpeg -v error -i "$file" -map 0:v:0 "${audio_map[@]}" -frames:v 1 -t 1 -f null -
    return
  fi
  docker run --rm \
    -v "$(dirname "$file"):/output:ro" \
    lscr.io/linuxserver/ffmpeg:latest \
    -v error -i "/output/$(basename "$file")" -map 0:v:0 "${audio_map[@]}" -frames:v 1 -t 1 -f null -
}

validate_clip() {
  local file="$1"
  local expected_duration="$2"
  local actual_duration codec pixel_format width height audio_codec

  [ -s "$file" ] || fail "Validation failed: $(basename "$file") is empty. Existing output was left unchanged."
  actual_duration="$(probe_output "$file" format=duration | head -n 1)"
  codec="$(probe_output "$file" stream=codec_name v:0 | head -n 1)"
  pixel_format="$(probe_output "$file" stream=pix_fmt v:0 | head -n 1)"
  width="$(probe_output "$file" stream=width v:0 | head -n 1)"
  height="$(probe_output "$file" stream=height v:0 | head -n 1)"

  is_number "$actual_duration" || fail "Validation failed: $(basename "$file") has no playable duration. Existing output was left unchanged."
  float_greater "$actual_duration" 0.05 || fail "Validation failed: $(basename "$file") is too short to play. Existing output was left unchanged."
  awk -v actual="$actual_duration" -v expected="$expected_duration" 'BEGIN {exit !(actual <= expected + 0.75 && (expected <= 1.0 || actual >= expected - 1.0))}' \
    || fail "Validation failed: $(basename "$file") duration is ${actual_duration}s; expected about ${expected_duration}s. Existing output was left unchanged."
  [ "$codec" = "h264" ] || fail "Validation failed: $(basename "$file") is not H.264. Existing output was left unchanged."
  [ "$pixel_format" = "yuv420p" ] || fail "Validation failed: $(basename "$file") is not yuv420p. Existing output was left unchanged."

  if [ "$VERTICAL_RENDER" = "1" ] && { [ "$width" != "$OUTPUT_WIDTH" ] || [ "$height" != "$OUTPUT_HEIGHT" ]; }; then
    fail "Validation failed: $(basename "$file") is ${width}x${height}, expected ${OUTPUT_WIDTH}x${OUTPUT_HEIGHT}. Existing output was left unchanged."
  fi

  if [ "$SOURCE_HAS_AUDIO" = "1" ]; then
    audio_codec="$(probe_output "$file" stream=codec_name a:0 | head -n 1)"
    [ -n "$audio_codec" ] || fail "Validation failed: audio is missing from $(basename "$file"). Existing output was left unchanged."
  fi

  decode_first_frame "$file" || fail "Validation failed: $(basename "$file") could not be decoded. Existing output was left unchanged."
}

render_interval() {
  local interval_start="$1"
  local interval_end="$2"
  local interval_duration clip_count index start remaining duration output
  interval_duration="$(awk -v start="$interval_start" -v end="$interval_end" 'BEGIN {printf "%.6f", end-start}')"
  clip_count="$(awk -v duration="$interval_duration" -v clip="$CLIP_LENGTH" 'BEGIN {print int((duration + clip - 0.000001) / clip)}')"

  for ((index=0; index<clip_count; index++)); do
    start="$(awk -v base="$interval_start" -v part_index="$index" -v clip="$CLIP_LENGTH" 'BEGIN {printf "%.6f", base + part_index*clip}')"
    remaining="$(awk -v end="$interval_end" -v start="$start" 'BEGIN {printf "%.6f", end-start}')"
    duration="$(awk -v remaining="$remaining" -v clip="$CLIP_LENGTH" 'BEGIN {printf "%.6f", remaining < clip ? remaining : clip}')"
    output="$STAGED_OUTPUT/${NAME}_Part_$(printf '%03d' "$PART_NUMBER").mp4"
    echo "Rendering $(basename "$output") from ${start}s for ${duration}s..."
    render_clip "$start" "$duration" "$output"
    validate_clip "$output" "$duration"
    PART_NUMBER=$((PART_NUMBER + 1))
  done
}

promote_output() {
  local backup=""
  if [ -e "$OUTDIR" ]; then
    backup="$JOB_ROOT/previous-output"
    mv -- "$OUTDIR" "$backup"
  fi

  if ! mv -- "$STAGED_OUTPUT" "$OUTDIR"; then
    if [ -n "$backup" ] && [ -e "$backup" ]; then
      mv -- "$backup" "$OUTDIR" || true
    fi
    fail "Could not promote validated output. Previous output was restored."
  fi

  if [ -n "$backup" ] && [ -e "$backup" ]; then
    rm -rf -- "$backup"
  fi
}

require_media_tools
set_stage "Inspecting episode" 6
EPISODE_DURATION="$(probe_source format=duration | head -n 1)"
is_number "$EPISODE_DURATION" || fail "Could not determine a valid episode duration. Existing output was left unchanged."
float_greater "$EPISODE_DURATION" 0.05 || fail "The episode is too short to process. Existing output was left unchanged."
if [ -n "$(probe_source stream=index a:0 | head -n 1)" ]; then
  SOURCE_HAS_AUDIO=1
else
  SOURCE_HAS_AUDIO=0
fi

THEME_START=""
THEME_END=""
THEME_SCORE=""
CREDITS_START=""
CONTENT_END="$EPISODE_DURATION"
REVIEW_REQUIRED=0
REVIEW_REASON=""
OPENING_GUARD=0

case "$OPENING_MODE" in
automatic)
  [ -f "$REF" ] || fail "Missing theme reference: $REF. Upload one from the dashboard. Existing output was left unchanged."
  [ "$SOURCE_HAS_AUDIO" = "1" ] || fail "Automatic opening-theme removal requires an audio track. Existing output was left unchanged."
  set_stage "Extracting episode audio" 12
  echo "Extracting episode audio..."
  extract_audio

  set_stage "Detecting opening theme" 27
  echo "Finding opening theme..."
  MATCH="$(detect_theme)" || fail "Theme detection failed. Existing output was left unchanged."
  THEME_START="$(printf '%s\n' "$MATCH" | awk -F= '$1 == "THEME_START" {print $2; exit}')"
  THEME_END="$(printf '%s\n' "$MATCH" | awk -F= '$1 == "THEME_END" {print $2; exit}')"
  THEME_SCORE="$(printf '%s\n' "$MATCH" | awk -F= '$1 == "THEME_SCORE" {print $2; exit}')"
  THEME_REVIEW="$(printf '%s\n' "$MATCH" | awk -F= '$1 == "THEME_REVIEW" {print $2; exit}')"
  THEME_REVIEW="${THEME_REVIEW:-0}"
  is_number "$THEME_START" && is_number "$THEME_END" && is_number "$THEME_SCORE" \
    || fail "Theme detection returned invalid timing data. Existing output was left unchanged."
  awk -v start="$THEME_START" -v end="$THEME_END" -v total="$EPISODE_DURATION" 'BEGIN {exit !(start >= 0 && end > start && end <= total + 0.05)}' \
    || fail "Detected theme timing is outside the episode. Existing output was left unchanged."
  OPENING_GUARD="$THEME_GUARD_SECONDS"
  if [ "$THEME_REVIEW" = "1" ]; then
    REVIEW_REQUIRED=1
    REVIEW_REASON="Opening match confidence ${THEME_SCORE} needs review."
  fi
  echo "Theme detected: ${THEME_START}s - ${THEME_END}s (score ${THEME_SCORE})"
  ;;
manual)
  is_number "$OPENING_START" && is_number "$OPENING_END" \
    || fail "Manual opening start and end must be valid seconds. Existing output was left unchanged."
  awk -v start="$OPENING_START" -v end="$OPENING_END" -v total="$EPISODE_DURATION" 'BEGIN {exit !(start >= 0 && end > start && end < total)}' \
    || fail "Manual opening range must be ordered and fall inside the episode. Existing output was left unchanged."
  THEME_START="$OPENING_START"
  THEME_END="$OPENING_END"
  set_stage "Using manual opening trim" 27 "Opening ${THEME_START}s-${THEME_END}s from ${PROFILE_NAME:-job options}."
  echo "Manual opening trim: ${THEME_START}s - ${THEME_END}s"
  ;;
disabled)
  set_stage "Opening theme included" 27 "Theme detection disabled for this episode."
  echo "Opening theme will be included."
  ;;
esac

case "$CREDITS_MODE" in
automatic)
  set_stage "Detecting end credits" 42
  echo "Finding credits..."
  CREDITS_RESULT="$("$SCRIPTS/find-credits.sh" "$INPUT")" || fail "Credits detection failed. Existing output was left unchanged."
  CREDITS_START="$(printf '%s\n' "$CREDITS_RESULT" | awk -F= '$1 == "CREDITS_START" {print $2; exit}')"
  CREDITS_REVIEW="$(printf '%s\n' "$CREDITS_RESULT" | awk -F= '$1 == "CREDITS_REVIEW" {print $2; exit}')"
  CREDITS_REVIEW="${CREDITS_REVIEW:-0}"
  is_number "$CREDITS_START" || fail "Credits detection returned invalid timing data. Existing output was left unchanged."
  awk -v start="$CREDITS_START" -v total="$EPISODE_DURATION" 'BEGIN {exit !(start > 0 && start <= total)}' \
    || fail "Detected credits timing is outside the episode. Existing output was left unchanged."
  CONTENT_END="$CREDITS_START"
  if [ "$CREDITS_REVIEW" = "1" ]; then
    REVIEW_REQUIRED=1
    REVIEW_REASON="${REVIEW_REASON}${REVIEW_REASON:+ }Automatic credits timing needs review."
  fi
  echo "Credits detected at: ${CREDITS_START}s"
  ;;
manual_start)
  is_number "$CREDITS_MANUAL_START" || fail "Manual credits start must be valid seconds. Existing output was left unchanged."
  awk -v start="$CREDITS_MANUAL_START" -v total="$EPISODE_DURATION" 'BEGIN {exit !(start > 0 && start <= total)}' \
    || fail "Manual credits start must fall inside the episode. Existing output was left unchanged."
  CREDITS_START="$CREDITS_MANUAL_START"
  CONTENT_END="$CREDITS_START"
  set_stage "Using manual credits trim" 42 "Credits begin at ${CREDITS_START}s from ${PROFILE_NAME:-job options}."
  echo "Manual credits start: ${CREDITS_START}s"
  ;;
final_duration)
  is_number "$CREDITS_FINAL_DURATION" || fail "Final credits duration must be valid seconds. Existing output was left unchanged."
  CONTENT_END="$(awk -v total="$EPISODE_DURATION" -v remove="$CREDITS_FINAL_DURATION" 'BEGIN {value=total-remove; if (remove <= 0 || value <= 0) exit 1; printf "%.6f", value}')" \
    || fail "Final credits duration must be shorter than the episode. Existing output was left unchanged."
  CREDITS_START="$CONTENT_END"
  set_stage "Using final-duration credits trim" 42 "Removing the final ${CREDITS_FINAL_DURATION}s from ${PROFILE_NAME:-job options}."
  echo "Removing final ${CREDITS_FINAL_DURATION}s as credits."
  ;;
disabled)
  set_stage "Ending credits included" 42 "Credit detection disabled for this episode."
  echo "Ending credits will be included."
  ;;
esac

if [ "$REVIEW_REQUIRED" = "1" ]; then
  write_review_status "$REVIEW_REASON"
  echo "$REVIEW_REASON Approve or adjust the suggested timing in the dashboard before processing."
  exit 2
fi

INTERVAL_STARTS=()
INTERVAL_ENDS=()

append_interval() {
  local start="$1"
  local end="$2"
  if awk -v start="$start" -v end="$end" 'BEGIN {exit !(end-start > 0.05)}'; then
    INTERVAL_STARTS+=("$start")
    INTERVAL_ENDS+=("$end")
  fi
}

if [ "$OPENING_MODE" != "disabled" ]; then
  awk -v end="$THEME_END" -v content_end="$CONTENT_END" 'BEGIN {exit !(end < content_end)}' \
    || fail "The detected opening theme overlaps the excluded credits or leaves no episode content after it. Existing output was left unchanged."
  BEFORE_END="$(awk -v start="$THEME_START" -v guard="$OPENING_GUARD" 'BEGIN {value=start-guard; if (value < 0) value=0; printf "%.6f", value}')"
  AFTER_START="$(awk -v end="$THEME_END" -v guard="$OPENING_GUARD" -v total="$EPISODE_DURATION" 'BEGIN {value=end+guard; if (value > total) value=total; printf "%.6f", value}')"
  append_interval 0 "$BEFORE_END"
  append_interval "$AFTER_START" "$CONTENT_END"
else
  append_interval 0 "$CONTENT_END"
fi

[ "${#INTERVAL_STARTS[@]}" -gt 0 ] || fail "No retained episode footage remains after exclusions. Existing output was left unchanged."

set_stage "Rendering and validating clips" 55
PART_NUMBER=1
for ((interval=0; interval<${#INTERVAL_STARTS[@]}; interval++)); do
  render_interval "${INTERVAL_STARTS[$interval]}" "${INTERVAL_ENDS[$interval]}"
done

CLIP_COUNT=$((PART_NUMBER - 1))
[ "$CLIP_COUNT" -gt 0 ] || fail "No clips were created. Existing output was left unchanged."
ACTUAL_COUNT="$(find "$STAGED_OUTPUT" -maxdepth 1 -type f -name '*.mp4' | wc -l | tr -d ' ')"
[ "$ACTUAL_COUNT" = "$CLIP_COUNT" ] || fail "Output validation count mismatch. Existing output was left unchanged."
if [ -n "$SOURCE_DIGEST" ]; then
  python3 "$PROVENANCE_TOOL" record "$BASE" "$INPUT" "$SOURCE_DIGEST" "$STAGED_OUTPUT" \
    || fail "Unable to validate source provenance; existing output was left unchanged."
fi

set_stage "Promoting validated output" 96
promote_output

SUMMARY="Opening mode ${OPENING_MODE}; credits mode ${CREDITS_MODE}; ${CLIP_COUNT} validated H.264 clip(s) with normalized timestamps."
if [ -n "$PROFILE_NAME" ]; then
  SUMMARY="$SUMMARY Profile: $PROFILE_NAME."
fi
write_status completed "Completed" 100 "$SUMMARY Clips saved to $OUTDIR"

echo
echo "Done. $SUMMARY"
echo "Clips saved to:"
echo "$OUTDIR"
