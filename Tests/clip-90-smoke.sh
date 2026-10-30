#!/bin/bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/cartoon-clip-90-XXXXXXXX")"
trap 'rm -rf -- "$TEST_ROOT"' EXIT
mkdir -p "$TEST_ROOT/Input" "$TEST_ROOT/Output" "$TEST_ROOT/bin"
if ! python3 -c 'import sys' >/dev/null 2>&1 && command -v python >/dev/null 2>&1; then
  printf '#!/bin/sh\nexec python "$@"\n' > "$TEST_ROOT/bin/python3"
  chmod +x "$TEST_ROOT/bin/python3"
  export PATH="$TEST_ROOT/bin:$PATH"
fi
SOURCE="$TEST_ROOT/Input/Synthetic.mp4"

ffmpeg -y -hide_banner -loglevel error \
  -f lavfi -i 'color=c=blue:s=240x240:r=3:d=95' \
  -f lavfi -i 'sine=frequency=440:sample_rate=48000:duration=95' \
  -c:v libx264 -preset ultrafast -pix_fmt yuv420p -c:a aac -shortest "$SOURCE"

CARTOON_CLIPPER_BASE="$TEST_ROOT" CARTOON_CLIPPER_SCRIPTS="$ROOT/Scripts" \
  CARTOON_CLIPPER_PRESET=ultrafast \
  bash "$ROOT/Scripts/clip-episode.sh" "$SOURCE" 90 0 0 1 240 426

FIRST="$TEST_ROOT/Output/Synthetic/Synthetic_Part_001.mp4"
LAST="$TEST_ROOT/Output/Synthetic/Synthetic_Part_002.mp4"
[ -s "$FIRST" ] && [ -s "$LAST" ]
[ "$(find "$TEST_ROOT/Output/Synthetic" -name 'Synthetic_Part_*.mp4' -type f | wc -l)" -eq 2 ]
for file in "$FIRST" "$LAST"; do
  [ "$(ffprobe -v error -select_streams v:0 -show_entries stream=width -of csv=p=0 "$file")" = 240 ]
  [ "$(ffprobe -v error -select_streams v:0 -show_entries stream=height -of csv=p=0 "$file")" = 426 ]
  [ "$(ffprobe -v error -select_streams v:0 -show_entries stream=codec_name -of csv=p=0 "$file")" = h264 ]
  [ "$(ffprobe -v error -select_streams a:0 -show_entries stream=codec_name -of csv=p=0 "$file")" = aac ]
done

FIRST_DURATION="$(ffprobe -v error -select_streams v:0 -show_entries stream=duration -of csv=p=0 "$FIRST")"
LAST_DURATION="$(ffprobe -v error -select_streams v:0 -show_entries stream=duration -of csv=p=0 "$LAST")"
awk -v first="$FIRST_DURATION" -v last="$LAST_DURATION" 'BEGIN {exit !(first > 89 && first < 91 && last > 4 && last < 6)}'
echo "90-second clip smoke test passed: sequential 90-second and short final clips retain vertical video and audio."
