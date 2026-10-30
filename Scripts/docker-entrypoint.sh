#!/bin/bash

set -Eeuo pipefail

BASE="${CARTOON_CLIPPER_BASE:-/data}"
SCRIPTS="${CARTOON_CLIPPER_SCRIPTS:-/app/Scripts}"
PORT="${PORT:-1124}"
WATCHER_PID=""
WEB_PID=""
PUBLISHER_PID=""

mkdir -p "$BASE/Input" "$BASE/Output" "$BASE/Output/Queue" "$BASE/Output/Published" \
  "$BASE/Output/Failed" "$BASE/Processed" "$BASE/Status" "$BASE/Config" "$BASE/tmp"
touch "$BASE/watcher.log"

shutdown() {
  trap - INT TERM EXIT
  if [[ "$WEB_PID" =~ ^[0-9]+$ ]]; then
    kill "$WEB_PID" 2>/dev/null || true
  fi
  if [[ "$WATCHER_PID" =~ ^[0-9]+$ ]]; then
    kill "$WATCHER_PID" 2>/dev/null || true
  fi
  if [[ "$PUBLISHER_PID" =~ ^[0-9]+$ ]]; then
    kill "$PUBLISHER_PID" 2>/dev/null || true
  fi
  wait "$WEB_PID" 2>/dev/null || true
  wait "$WATCHER_PID" 2>/dev/null || true
  wait "$PUBLISHER_PID" 2>/dev/null || true
}

trap shutdown INT TERM EXIT

CARTOON_CLIPPER_BASE="$BASE" CARTOON_CLIPPER_SCRIPTS="$SCRIPTS" \
  "$SCRIPTS/watch-input.sh" >> "$BASE/watcher.log" 2>&1 &
WATCHER_PID=$!

CARTOON_CLIPPER_BASE="$BASE" CARTOON_CLIPPER_SCRIPTS="$SCRIPTS" \
  python3 "$SCRIPTS/facebook-publisher.py" >> "$BASE/publisher.log" 2>&1 &
PUBLISHER_PID=$!

gunicorn \
  --chdir /app \
  --bind "0.0.0.0:$PORT" \
  --workers "${CARTOON_CLIPPER_WEB_WORKERS:-1}" \
  --threads "${CARTOON_CLIPPER_WEB_THREADS:-8}" \
  --timeout "${CARTOON_CLIPPER_WEB_TIMEOUT:-0}" \
  --access-logfile - \
  --error-logfile - \
  UI.app:app &
WEB_PID=$!

wait -n "$WATCHER_PID" "$PUBLISHER_PID" "$WEB_PID"
EXIT_CODE=$?
exit "$EXIT_CODE"
