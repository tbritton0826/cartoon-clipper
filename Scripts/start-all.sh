#!/bin/bash

set -Eeuo pipefail

BASE="${CARTOON_CLIPPER_BASE:-/mnt/user/Cartoon-Clipper}"

CARTOON_CLIPPER_BASE="$BASE" "$BASE/Scripts/start-docker.sh"
