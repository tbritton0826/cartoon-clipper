#!/bin/bash

set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT

mkdir -p "$TEST_ROOT/Input" "$TEST_ROOT/Output" "$TEST_ROOT/Processed" \
  "$TEST_ROOT/Status" "$TEST_ROOT/Config" "$TEST_ROOT/tmp"

SOURCE="$TEST_ROOT/Input/Synthetic_Episode.mp4"
ffmpeg -y -hide_banner -loglevel error \
  -f lavfi -i "testsrc2=size=640x360:rate=24:duration=12" \
  -f lavfi -i "sine=frequency=440:sample_rate=48000:duration=12" \
  -map 0:v:0 -map 1:a:0 -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest "$SOURCE"

CARTOON_CLIPPER_BASE="$TEST_ROOT" CARTOON_CLIPPER_SCRIPTS="$ROOT/Scripts" \
  "$ROOT/Scripts/clip-episode.sh" "$SOURCE" 10 0 0 1 360 640

OUTPUT="$TEST_ROOT/Output/Synthetic_Episode"
FIRST="$OUTPUT/Synthetic_Episode_Part_001.mp4"
SECOND="$OUTPUT/Synthetic_Episode_Part_002.mp4"
[ -f "$FIRST" ] && [ -f "$SECOND" ]
[ "$(find "$OUTPUT" -maxdepth 1 -type f -name '*.mp4' | wc -l | tr -d ' ')" = "2" ]

for clip in "$FIRST" "$SECOND"; do
  [ "$(ffprobe -v error -select_streams v:0 -show_entries stream=codec_name -of csv=p=0 "$clip")" = "h264" ]
  [ "$(ffprobe -v error -select_streams v:0 -show_entries stream=pix_fmt -of csv=p=0 "$clip")" = "yuv420p" ]
  [ "$(ffprobe -v error -select_streams v:0 -show_entries stream=width -of csv=p=0 "$clip")" = "360" ]
  [ "$(ffprobe -v error -select_streams v:0 -show_entries stream=height -of csv=p=0 "$clip")" = "640" ]
  [ -n "$(ffprobe -v error -select_streams a:0 -show_entries stream=codec_name -of csv=p=0 "$clip")" ]
  ffmpeg -v error -i "$clip" -map 0:v:0 -frames:v 1 -f null -
done

FIRST_DURATION="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$FIRST")"
SECOND_DURATION="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$SECOND")"
awk -v value="$FIRST_DURATION" 'BEGIN {exit !(value >= 9.5 && value <= 10.5)}'
awk -v value="$SECOND_DURATION" 'BEGIN {exit !(value >= 1.5 && value <= 2.5)}'

SILENT_SOURCE="$TEST_ROOT/Input/Silent_Episode.mp4"
ffmpeg -y -hide_banner -loglevel error \
  -f lavfi -i "testsrc2=size=640x360:rate=24:duration=3" \
  -map 0:v:0 -c:v libx264 -pix_fmt yuv420p "$SILENT_SOURCE"

CARTOON_CLIPPER_BASE="$TEST_ROOT" CARTOON_CLIPPER_SCRIPTS="$ROOT/Scripts" \
  "$ROOT/Scripts/clip-episode.sh" "$SILENT_SOURCE" 10 0 0 1 360 640

SILENT_OUTPUT="$TEST_ROOT/Output/Silent_Episode/Silent_Episode_Part_001.mp4"
[ -f "$SILENT_OUTPUT" ]
[ -z "$(ffprobe -v error -select_streams a:0 -show_entries stream=index -of csv=p=0 "$SILENT_OUTPUT")" ]
ffmpeg -v error -i "$SILENT_OUTPUT" -map 0:v:0 -frames:v 1 -f null -

TRIM_SOURCE="$TEST_ROOT/Input/Manual_Trim_Episode.mp4"
ffmpeg -y -hide_banner -loglevel error \
  -f lavfi -i "testsrc2=size=640x360:rate=24:duration=26" \
  -f lavfi -i "sine=frequency=660:sample_rate=48000:duration=26" \
  -map 0:v:0 -map 1:a:0 -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest "$TRIM_SOURCE"

CARTOON_CLIPPER_BASE="$TEST_ROOT" CARTOON_CLIPPER_SCRIPTS="$ROOT/Scripts" \
  CARTOON_CLIPPER_OPENING_MODE=manual CARTOON_CLIPPER_OPENING_START=5 CARTOON_CLIPPER_OPENING_END=10 \
  CARTOON_CLIPPER_CREDITS_MODE=final_duration CARTOON_CLIPPER_CREDITS_FINAL_DURATION=4 \
  "$ROOT/Scripts/clip-episode.sh" "$TRIM_SOURCE" 10 0 0 1 360 640

TRIM_OUTPUT="$TEST_ROOT/Output/Manual_Trim_Episode"
[ "$(find "$TRIM_OUTPUT" -maxdepth 1 -type f -name '*.mp4' | wc -l | tr -d ' ')" = "3" ]
for part in 001 002 003; do
  [ -f "$TRIM_OUTPUT/Manual_Trim_Episode_Part_${part}.mp4" ]
done
TRIM_ONE="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$TRIM_OUTPUT/Manual_Trim_Episode_Part_001.mp4")"
TRIM_TWO="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$TRIM_OUTPUT/Manual_Trim_Episode_Part_002.mp4")"
TRIM_THREE="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$TRIM_OUTPUT/Manual_Trim_Episode_Part_003.mp4")"
awk -v value="$TRIM_ONE" 'BEGIN {exit !(value >= 4.5 && value <= 5.5)}'
awk -v value="$TRIM_TWO" 'BEGIN {exit !(value >= 9.5 && value <= 10.5)}'
awk -v value="$TRIM_THREE" 'BEGIN {exit !(value >= 1.5 && value <= 2.5)}'

echo "Synthetic integration test passed: synchronized audio, silent video, and separate manual-trim intervals with continuous numbering."
