#!/bin/bash

set -Eeuo pipefail

BASE="${CARTOON_CLIPPER_BASE:-/mnt/user/Cartoon-Clipper}"
PORT="${CARTOON_CLIPPER_PORT:-1124}"
CONTAINER_NAME="cartoon-clipper"
IMAGE_NAME="cartoon-clipper:local"

if [ ! -f "$BASE/Dockerfile" ]; then
  echo "Dockerfile not found at $BASE/Dockerfile"
  exit 1
fi

if [ -x "$BASE/Scripts/stop-watcher.sh" ]; then
  CARTOON_CLIPPER_BASE="$BASE" "$BASE/Scripts/stop-watcher.sh" >/dev/null 2>&1 || true
fi

OLD_PID_FILE="$BASE/Status/watcher.pid"
if [ -f "$OLD_PID_FILE" ]; then
  OLD_PID="$(cat "$OLD_PID_FILE" 2>/dev/null || true)"
  if [[ "$OLD_PID" =~ ^[0-9]+$ ]] && kill -0 "$OLD_PID" 2>/dev/null; then
    echo "The older host watcher is still shutting down (PID $OLD_PID). Wait a few seconds and run this command again."
    exit 1
  fi
fi

docker rm -f cartoon-clipper-ui >/dev/null 2>&1 || true
docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true

echo "Building Cartoon Clipper..."
docker build \
  --build-arg "APP_VERSION=$(cat "$BASE/VERSION" 2>/dev/null || printf local)" \
  -t "$IMAGE_NAME" \
  "$BASE"

docker run -d \
  --name "$CONTAINER_NAME" \
  --restart unless-stopped \
  -p "$PORT:1124" \
  -e TZ="${TZ:-America/New_York}" \
  -e CARTOON_CLIPPER_BASE=/data \
  -e CARTOON_CLIPPER_SCRIPTS=/app/Scripts \
  -v "$BASE:/data" \
  "$IMAGE_NAME" >/dev/null

echo "Cartoon Clipper started as one Docker application."
echo "Open: http://$(hostname -I | awk '{print $1}'):$PORT"
