#!/bin/bash

set -u

BASE="${CARTOON_CLIPPER_BASE:-/mnt/user/Cartoon-Clipper}"
SCRIPTS="${CARTOON_CLIPPER_SCRIPTS:-$BASE/Scripts}"
INPUT="$BASE/Input"
PROCESSED="$BASE/Processed"
STATUS="$BASE/Status"
CONFIG="$BASE/Config/processing.conf"
PROFILES="$BASE/Config/trimming-profiles.json"
PROFILE_RESOLVER="$BASE/UI/profile_rules.py"
CLIPPER="$SCRIPTS/clip-episode.sh"
AUTOMATION_STATUS="$SCRIPTS/automation-status.py"
HEARTBEAT="$STATUS/watcher.heartbeat"
PID_FILE="$STATUS/watcher.pid"
HEARTBEAT_PID=""
PROFILE_OPTIONS=""

mkdir -p "$INPUT" "$PROCESSED" "$STATUS"

read_value() {
  local file="$1"
  local key="$2"
  [ -f "$file" ] || return 0
  awk -F= -v wanted="$key" '$1 == wanted {print substr($0, index($0, "=") + 1); exit}' "$file" 2>/dev/null || true
}

job_setting() {
  local job_file="$1"
  local key="$2"
  local fallback="$3"
  local value
  value="$(read_value "$job_file" "$key")"
  if [ -z "$value" ] && [ -n "$PROFILE_OPTIONS" ]; then
    value="$(printf '%s\n' "$PROFILE_OPTIONS" | awk -F= -v wanted="$key" '$1 == wanted {print substr($0, index($0, "=") + 1); exit}')"
  fi
  if [ -z "$value" ]; then
    value="$(read_value "$CONFIG" "$key")"
  fi
  printf '%s' "${value:-$fallback}"
}

write_heartbeat() {
  local temporary="$HEARTBEAT.tmp.$$"
  date +%s > "$temporary"
  mv -f -- "$temporary" "$HEARTBEAT"
}

cleanup() {
  if [[ "$HEARTBEAT_PID" =~ ^[0-9]+$ ]]; then
    kill "$HEARTBEAT_PID" 2>/dev/null || true
    wait "$HEARTBEAT_PID" 2>/dev/null || true
  fi
  rm -f -- "$HEARTBEAT"
  if [ -f "$PID_FILE" ] && [ "$(cat "$PID_FILE" 2>/dev/null || true)" = "$$" ]; then
    rm -f -- "$PID_FILE"
  fi
}

trap cleanup EXIT
trap 'exit 0' INT TERM

heartbeat_loop() {
  while true; do
    write_heartbeat
    sleep 5
  done
}

heartbeat_loop &
HEARTBEAT_PID=$!

echo "Watching $INPUT for new episodes..."

while true; do
  while IFS= read -r -d '' FILE; do
    NAME="$(basename "$FILE")"
    MARKER="$PROCESSED/$NAME.done"
    JOB_FILE="$STATUS/$NAME.job"
    STATUS_FILE="$STATUS/$NAME.status"
    OUTPUT_NAME="${NAME%.*}"
    STATUS_NAME="$NAME"
    RELATIVE="${FILE#"$INPUT"/}"
    if [[ "$RELATIVE" == */* ]]; then
      SUFFIX="$(printf '%s' "$RELATIVE" | sha256sum | cut -c1-16)"
      OUTPUT_NAME="${NAME%.*}--$SUFFIX"
      STATUS_NAME="$NAME--$SUFFIX"
      MARKER="$PROCESSED/$OUTPUT_NAME.done"
      JOB_FILE="$STATUS/$STATUS_NAME.job"
      STATUS_FILE="$STATUS/$STATUS_NAME.status"
    fi

    if [ -f "$MARKER" ]; then
      continue
    fi
    if [ "$(read_value "$STATUS_FILE" state)" = "review" ]; then
      continue
    fi
    if [ -f "$AUTOMATION_STATUS" ] && ! python3 "$AUTOMATION_STATUS" "$BASE/Config/publishing.db"; then
      continue
    fi
    # Avoid processing files still being copied into the input share.
    STABLE_BEFORE="$(stat -c '%s:%Y' -- "$FILE" 2>/dev/null || true)"
    [ -n "$STABLE_BEFORE" ] || continue
    sleep "${CARTOON_CLIPPER_STABLE_SECONDS:-10}"
    STABLE_AFTER="$(stat -c '%s:%Y' -- "$FILE" 2>/dev/null || true)"
    [ "$STABLE_BEFORE" = "$STABLE_AFTER" ] || continue
    if [ -f "$AUTOMATION_STATUS" ] && ! python3 "$AUTOMATION_STATUS" "$BASE/Config/publishing.db"; then
      continue
    fi

    echo
    echo "Found new episode:"
    echo "$FILE"

    PROFILE_OPTIONS=""
    if command -v python3 >/dev/null 2>&1 && [ -f "$PROFILE_RESOLVER" ]; then
      PROFILE_OPTIONS="$(python3 "$PROFILE_RESOLVER" "$PROFILES" "$NAME" 2>>"$BASE/watcher.log" || true)"
    fi

    EXCLUDE_THEME="$(job_setting "$JOB_FILE" exclude_theme 1)"
    EXCLUDE_CREDITS="$(job_setting "$JOB_FILE" exclude_credits 1)"
    CLIP_LENGTH="$(job_setting "$JOB_FILE" clip_length 90)"
    VERTICAL_RENDER="$(job_setting "$JOB_FILE" vertical_render 1)"
    OUTPUT_WIDTH="$(job_setting "$JOB_FILE" output_width 1080)"
    OUTPUT_HEIGHT="$(job_setting "$JOB_FILE" output_height 1920)"
    OPENING_MODE="$(job_setting "$JOB_FILE" opening_mode "")"
    OPENING_START="$(job_setting "$JOB_FILE" opening_start "")"
    OPENING_END="$(job_setting "$JOB_FILE" opening_end "")"
    CREDITS_MODE="$(job_setting "$JOB_FILE" credits_mode "")"
    CREDITS_START="$(job_setting "$JOB_FILE" credits_start "")"
    CREDITS_FINAL_DURATION="$(job_setting "$JOB_FILE" credits_final_duration "")"
    PROFILE_NAME="$(job_setting "$JOB_FILE" profile_name "")"
    case "$EXCLUDE_THEME" in 0|1) ;; *) EXCLUDE_THEME=1 ;; esac
    case "$EXCLUDE_CREDITS" in 0|1) ;; *) EXCLUDE_CREDITS=1 ;; esac
    case "$VERTICAL_RENDER" in 0|1) ;; *) VERTICAL_RENDER=1 ;; esac
    [ -n "$OPENING_MODE" ] || { [ "$EXCLUDE_THEME" = "1" ] && OPENING_MODE=automatic || OPENING_MODE=disabled; }
    [ -n "$CREDITS_MODE" ] || { [ "$EXCLUDE_CREDITS" = "1" ] && CREDITS_MODE=automatic || CREDITS_MODE=disabled; }
    if ! [[ "$CLIP_LENGTH" =~ ^[0-9]+$ ]] || [ "$CLIP_LENGTH" -lt 10 ] || [ "$CLIP_LENGTH" -gt 3600 ]; then
      CLIP_LENGTH=90
    fi
    if ! [[ "$OUTPUT_WIDTH" =~ ^[0-9]+$ ]] || [ "$OUTPUT_WIDTH" -lt 240 ] || [ "$OUTPUT_WIDTH" -gt 7680 ] || [ $((OUTPUT_WIDTH % 2)) -ne 0 ]; then
      OUTPUT_WIDTH=1080
    fi
    if ! [[ "$OUTPUT_HEIGHT" =~ ^[0-9]+$ ]] || [ "$OUTPUT_HEIGHT" -lt 240 ] || [ "$OUTPUT_HEIGHT" -gt 7680 ] || [ $((OUTPUT_HEIGHT % 2)) -ne 0 ]; then
      OUTPUT_HEIGHT=1920
    fi

    echo "Options: opening=$OPENING_MODE, credits=$CREDITS_MODE, clip length=${CLIP_LENGTH}s, vertical=$VERTICAL_RENDER, resolution=${OUTPUT_WIDTH}x${OUTPUT_HEIGHT}${PROFILE_NAME:+, profile=$PROFILE_NAME}"

    if CARTOON_CLIPPER_BASE="$BASE" CARTOON_CLIPPER_SCRIPTS="$SCRIPTS" \
      CARTOON_CLIPPER_OUTPUT_NAME="$OUTPUT_NAME" CARTOON_CLIPPER_STATUS_NAME="$STATUS_NAME" \
      CARTOON_CLIPPER_OPENING_MODE="$OPENING_MODE" \
      CARTOON_CLIPPER_OPENING_START="$OPENING_START" \
      CARTOON_CLIPPER_OPENING_END="$OPENING_END" \
      CARTOON_CLIPPER_CREDITS_MODE="$CREDITS_MODE" \
      CARTOON_CLIPPER_CREDITS_START="$CREDITS_START" \
      CARTOON_CLIPPER_CREDITS_FINAL_DURATION="$CREDITS_FINAL_DURATION" \
      CARTOON_CLIPPER_PROFILE_NAME="$PROFILE_NAME" \
      python3 "$SCRIPTS/start-guarded-job.py" "$BASE" "$CLIPPER" "$FILE" "$CLIP_LENGTH" "$EXCLUDE_THEME" "$EXCLUDE_CREDITS" "$VERTICAL_RENDER" "$OUTPUT_WIDTH" "$OUTPUT_HEIGHT"; then
      touch "$MARKER"
      echo "Finished: $NAME"
    else
      RESULT=$?
      if [ "$RESULT" -eq 3 ]; then
        echo "Automation paused; $NAME remains queued."
      elif [ "$RESULT" -eq 2 ]; then
        echo "REVIEW REQUIRED: $NAME"
      else
        echo "FAILED: $NAME"
      fi
    fi
  done < <(
    find "$INPUT" -type f \( \
      -iname "*.mp4" -o \
      -iname "*.mkv" -o \
      -iname "*.mov" -o \
      -iname "*.avi" -o \
      -iname "*.m4v" -o \
      -iname "*.webm" \
    \) -print0
  )

  sleep 5
done
