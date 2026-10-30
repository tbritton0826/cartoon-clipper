#!/bin/bash

set -Eeuo pipefail

INPUT="${1:-}"

if [ -z "$INPUT" ] || [ ! -f "$INPUT" ]; then
  echo "Usage: $0 /path/to/episode.mp4"
  exit 1
fi

DIR="$(dirname "$INPUT")"
FILE="$(basename "$INPUT")"

if command -v ffprobe >/dev/null 2>&1 && command -v ffmpeg >/dev/null 2>&1; then
  DURATION="$(
    ffprobe -v error \
      -show_entries format=duration \
      -of default=noprint_wrappers=1:nokey=1 \
      "$INPUT"
  )"
else
  command -v docker >/dev/null 2>&1 || {
    echo "FFmpeg and ffprobe are not installed."
    exit 1
  }
  DURATION="$(
    docker run --rm \
      --entrypoint ffprobe \
      -v "$DIR:/input:ro" \
      lscr.io/linuxserver/ffmpeg:latest \
      -v error \
      -show_entries format=duration \
      -of default=noprint_wrappers=1:nokey=1 \
      "/input/$FILE"
  )"
fi

if ! awk -v duration="$DURATION" 'BEGIN {exit !(duration ~ /^[0-9]+([.][0-9]+)?$/ && duration > 0)}'; then
  echo "Could not determine a valid video duration." >&2
  exit 1
fi

SCAN_SECONDS="${CARTOON_CLIPPER_CREDITS_SCAN_SECONDS:-90}"
BLACK_SECONDS="${CARTOON_CLIPPER_CREDITS_BLACK_SECONDS:-0.75}"
SCAN_START="$(awk -v duration="$DURATION" -v scan="$SCAN_SECONDS" 'BEGIN {x=duration-scan; if (x < 0) x=0; printf "%.6f", x}')"

if command -v ffmpeg >/dev/null 2>&1; then
  BLACK_START="$(
    ffmpeg -nostdin -hide_banner -ss "$SCAN_START" -i "$INPUT" \
      -vf "setpts=PTS-STARTPTS,blackdetect=d=${BLACK_SECONDS}:pix_th=0.10" \
      -an -f null - 2>&1 |
    awk -F'black_start:' '/black_start:/ {
      if (!found) {
        split($2,a," ");
        print a[1];
        found=1
      }
    }'
  )"
else
  BLACK_START="$(
    docker run --rm \
      -v "$DIR:/input:ro" \
      lscr.io/linuxserver/ffmpeg:latest \
      -nostdin \
      -hide_banner \
      -ss "$SCAN_START" \
      -i "/input/$FILE" \
      -vf "setpts=PTS-STARTPTS,blackdetect=d=${BLACK_SECONDS}:pix_th=0.10" \
      -an -f null - 2>&1 |
    awk -F'black_start:' '/black_start:/ {
      if (!found) {
        split($2,a," ");
        print a[1];
        found=1
      }
    }'
  )"
fi

if [ -z "$BLACK_START" ]; then
  echo "CREDITS_START="
  exit 1
fi

CREDITS_START="$(awk -v scan="$SCAN_START" -v black="$BLACK_START" 'BEGIN {printf "%.6f", scan+black}')"
if ! awk -v start="$CREDITS_START" -v duration="$DURATION" 'BEGIN {exit !(start > 0 && start <= duration)}'; then
  echo "CREDITS_START="
  exit 1
fi
CREDITS_REVIEW_WINDOW="${CARTOON_CLIPPER_CREDITS_REVIEW_WINDOW:-75}"
CREDITS_REVIEW="$(awk -v start="$CREDITS_START" -v duration="$DURATION" -v window="$CREDITS_REVIEW_WINDOW" 'BEGIN {print (duration-start > window) ? 1 : 0}')"
echo "CREDITS_START=$CREDITS_START"
echo "CREDITS_REVIEW=$CREDITS_REVIEW"
