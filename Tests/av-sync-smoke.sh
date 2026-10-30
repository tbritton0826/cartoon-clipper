#!/bin/bash

set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT
mkdir -p "$TEST_ROOT/Input" "$TEST_ROOT/Output" "$TEST_ROOT/Processed" \
  "$TEST_ROOT/Status" "$TEST_ROOT/Config" "$TEST_ROOT/tmp" "$TEST_ROOT/build"

make_marker_source() {
  local name="$1"
  local offset="$2"
  local video="$TEST_ROOT/build/${name}-video.mp4"
  local audio="$TEST_ROOT/build/${name}-audio.wav"
  local source="$TEST_ROOT/Input/${name}.mkv"

  ffmpeg -y -hide_banner -loglevel error \
    -f lavfi -i "color=c=black:s=320x180:r=25:d=70" \
    -vf "drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='between(t,2,2.4)+between(t,32,32.4)+between(t,62,62.4)'" \
    -c:v libx264 -preset ultrafast -pix_fmt yuv420p "$video"
  ffmpeg -y -hide_banner -loglevel error \
    -f lavfi -i "aevalsrc=if(between(t\,2\,2.4)+between(t\,32\,32.4)+between(t\,62\,62.4)\,0.8*sin(2*PI*1000*t)\,0):s=48000:d=70" \
    -c:a pcm_s16le "$audio"
  ffmpeg -y -hide_banner -loglevel error \
    -i "$video" -itsoffset "$offset" -i "$audio" \
    -map 0:v:0 -map 1:a:0 -c:v copy -c:a aac "$source"
}

marker_time_video() {
  ffmpeg -hide_banner -loglevel info -i "$1" \
    -vf "blackdetect=d=0.1:pix_th=0.90" -an -f null - 2>&1 |
    awk -F'black_end:' '/black_end:/ {split($2,a," "); print a[1]; exit}'
}

marker_time_audio() {
  ffmpeg -hide_banner -loglevel info -i "$1" \
    -af "silencedetect=noise=-35dB:d=0.1" -vn -f null - 2>&1 |
    awk -F'silence_end: ' '/silence_end:/ {split($2,a," "); print a[1]; exit}'
}

assert_marker_offset() {
  local clip="$1"
  local expected="$2"
  local label="$3"
  local video_time audio_time
  video_time="$(marker_time_video "$clip")"
  audio_time="$(marker_time_audio "$clip")"
  [ -n "$video_time" ] && [ -n "$audio_time" ]
  awk -v video="$video_time" -v audio="$audio_time" -v expected="$expected" -v label="$label" '
    BEGIN {
      difference=audio-video;
      delta=difference-expected;
      if (delta < 0) delta=-delta;
      if (delta > 0.12) {
        printf "%s sync failed: video=%s audio=%s offset=%s expected=%s\n", label, video, audio, difference, expected > "/dev/stderr";
        exit 1;
      }
    }'
}

run_sync_case() {
  local name="$1"
  local offset="$2"
  local output="$TEST_ROOT/Output/$name"
  make_marker_source "$name" "$offset"
  CARTOON_CLIPPER_BASE="$TEST_ROOT" CARTOON_CLIPPER_SCRIPTS="$ROOT/Scripts" \
    CARTOON_CLIPPER_PRESET=ultrafast CARTOON_CLIPPER_CRF=28 \
    CARTOON_CLIPPER_OPENING_MODE=disabled CARTOON_CLIPPER_CREDITS_MODE=disabled \
    "$ROOT/Scripts/clip-episode.sh" "$TEST_ROOT/Input/${name}.mkv" 20 0 0 1 240 426
  assert_marker_offset "$output/${name}_Part_001.mp4" "$offset" "$name beginning dialogue"
  assert_marker_offset "$output/${name}_Part_002.mp4" "$offset" "$name middle dialogue"
  assert_marker_offset "$output/${name}_Part_004.mp4" "$offset" "$name late dialogue"
}

run_sync_case Aligned_Dialogue 0
run_sync_case Intentional_Offset_Dialogue 0.25

MP3="$TEST_ROOT/build/damaged-audio.mp3"
ffmpeg -y -hide_banner -loglevel error -f lavfi -i "sine=frequency=550:sample_rate=48000:duration=12" -c:a libmp3lame -b:a 128k "$MP3"
dd if=/dev/zero of="$MP3" bs=1 seek=24000 count=256 conv=notrunc status=none
ffmpeg -y -hide_banner -loglevel error \
  -f lavfi -i "testsrc2=size=320x180:rate=25:duration=12" \
  -fflags +genpts+discardcorrupt -err_detect ignore_err -i "$MP3" \
  -map 0:v:0 -map 1:a:0 -c:v libx264 -preset ultrafast -pix_fmt yuv420p -c:a copy -shortest \
  "$TEST_ROOT/Input/Damaged_MP3.mkv"
CARTOON_CLIPPER_BASE="$TEST_ROOT" CARTOON_CLIPPER_SCRIPTS="$ROOT/Scripts" \
  CARTOON_CLIPPER_PRESET=ultrafast CARTOON_CLIPPER_CRF=28 \
  CARTOON_CLIPPER_OPENING_MODE=disabled CARTOON_CLIPPER_CREDITS_MODE=disabled \
  "$ROOT/Scripts/clip-episode.sh" "$TEST_ROOT/Input/Damaged_MP3.mkv" 10 0 0 1 240 426
[ -n "$(ffprobe -v error -select_streams a:0 -show_entries stream=codec_name -of csv=p=0 "$TEST_ROOT/Output/Damaged_MP3/Damaged_MP3_Part_001.mp4")" ]

echo "A/V sync test passed at beginning, middle, and late markers; intentional 250 ms offset and damaged MP3 input were preserved/handled."
