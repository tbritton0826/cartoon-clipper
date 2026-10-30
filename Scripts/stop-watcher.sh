#!/bin/bash

set -u

BASE="${CARTOON_CLIPPER_BASE:-/mnt/user/Cartoon-Clipper}"
PID_FILE="$BASE/Status/watcher.pid"
HEARTBEAT="$BASE/Status/watcher.heartbeat"
WATCHER="$BASE/Scripts/watch-input.sh"

if [ ! -f "$PID_FILE" ]; then
  echo "Cartoon Clipper watcher is not running."
  exit 0
fi

WATCHER_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
if ! [[ "$WATCHER_PID" =~ ^[0-9]+$ ]] || \
  ! kill -0 "$WATCHER_PID" 2>/dev/null || \
  ! ps -p "$WATCHER_PID" -o args= 2>/dev/null | grep -Fq "$WATCHER"; then
  rm -f -- "$PID_FILE"
  rm -f -- "$HEARTBEAT"
  echo "Removed a stale watcher PID file."
  exit 0
fi

kill "$WATCHER_PID"

for _attempt in 1 2 3 4 5; do
  if ! kill -0 "$WATCHER_PID" 2>/dev/null; then
    echo "Cartoon Clipper watcher stopped."
    exit 0
  fi
  sleep 1
done

echo "Watcher received the stop request but is still shutting down."
