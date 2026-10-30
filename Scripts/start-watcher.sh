#!/bin/bash

set -Eeuo pipefail

BASE="${CARTOON_CLIPPER_BASE:-/mnt/user/Cartoon-Clipper}"
WATCHER="$BASE/Scripts/watch-input.sh"
PID_FILE="$BASE/Status/watcher.pid"
LOG_FILE="$BASE/watcher.log"
HEARTBEAT="$BASE/Status/watcher.heartbeat"

mkdir -p "$BASE/Status"

heartbeat_is_fresh() {
  [ -f "$HEARTBEAT" ] || return 1
  local now modified
  now="$(date +%s)"
  modified="$(stat -c %Y "$HEARTBEAT" 2>/dev/null || printf 0)"
  [ $((now - modified)) -le 35 ]
}

is_watcher_process() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  ps -p "$pid" -o args= 2>/dev/null | grep -Fq "$WATCHER"
}

stop_unhealthy_watcher() {
  local pid="$1"
  echo "Found watcher PID $pid without a current heartbeat; restarting it."
  kill "$pid" 2>/dev/null || true
  for _attempt in 1 2 3 4 5; do
    is_watcher_process "$pid" || return 0
    sleep 1
  done
  echo "The unhealthy watcher did not stop. Run Scripts/stop-watcher.sh and try again."
  exit 1
}

if [ -f "$PID_FILE" ]; then
  EXISTING_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if is_watcher_process "$EXISTING_PID"; then
    if heartbeat_is_fresh; then
      echo "Cartoon Clipper watcher is already running with PID $EXISTING_PID."
      exit 0
    fi
    stop_unhealthy_watcher "$EXISTING_PID"
  fi
  rm -f -- "$PID_FILE" "$HEARTBEAT"
fi

EXISTING_PID="$(pgrep -f "$WATCHER" | head -n 1 || true)"
if is_watcher_process "$EXISTING_PID"; then
  if heartbeat_is_fresh; then
    echo "$EXISTING_PID" > "$PID_FILE"
    echo "Cartoon Clipper watcher is already running with PID $EXISTING_PID."
    exit 0
  fi
  stop_unhealthy_watcher "$EXISTING_PID"
fi

nohup env CARTOON_CLIPPER_BASE="$BASE" "$WATCHER" >> "$LOG_FILE" 2>&1 < /dev/null &
WATCHER_PID=$!
echo "$WATCHER_PID" > "$PID_FILE"

sleep 1
if ! kill -0 "$WATCHER_PID" 2>/dev/null; then
  echo "Watcher failed to start. Check $LOG_FILE"
  exit 1
fi

echo "Cartoon Clipper watcher started with PID $WATCHER_PID."
echo "The watcher will keep running after this terminal closes."
