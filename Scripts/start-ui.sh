#!/bin/bash

set -Eeuo pipefail

BASE="${CARTOON_CLIPPER_BASE:-/mnt/user/Cartoon-Clipper}"

echo "The dashboard and watcher now run together in one container."
CARTOON_CLIPPER_BASE="$BASE" "$BASE/Scripts/start-docker.sh"
