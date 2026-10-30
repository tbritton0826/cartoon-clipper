#!/bin/bash

set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT

mkdir -p "$TEST_ROOT/Output/Episode_One" "$TEST_ROOT/Config" "$TEST_ROOT/tmp"
mkdir -p "$TEST_ROOT/Processed"
touch "$TEST_ROOT/Processed/Episode_One.mp4.done"
MASTER="$TEST_ROOT/Output/Episode_One/Episode_One_Part_001.mp4"
ffmpeg -y -hide_banner -loglevel error \
  -f lavfi -i "testsrc2=size=540x960:rate=30:duration=6" \
  -f lavfi -i "sine=frequency=660:sample_rate=48000:duration=6" \
  -map 0:v:0 -map 1:a:0 -c:v libx264 -preset ultrafast -pix_fmt yuv420p -c:a aac -shortest "$MASTER"
BEFORE="$(sha256sum "$MASTER" | awk '{print $1}')"

python - "$TEST_ROOT" "$ROOT" <<'PY'
import sys
import subprocess
import re
from pathlib import Path

base = Path(sys.argv[1])
sys.path.insert(0, sys.argv[2])

from UI.facebook_publishing import PublishingService, _render_segment, _probe_media


class Vault:
    def load(self): return "mock-page-token-long-enough"
    def configured(self): return True
    def save(self, _token): pass
    def disconnect(self): pass


class Meta:
    finished = False
    uploaded_path = None
    def test_connection(self, _token):
        return {"page_id": "123456789012345", "page_name": "Test Page", "expires_at": None}

    def start_reel(self, _token):
        return {"video_id": "mock-video", "upload_url": "https://rupload.facebook.com/mock-video"}

    def upload_reel(self, _token, _url, path, progress):
        assert path.is_file() and path.stat().st_size > 0
        self.uploaded_path = path
        progress(50)
        progress(100)
        return {"success": True}

    def finish_reel(self, _token, _video_id, _description):
        self.finished = True
        return {"success": True, "post_id": "mock-post"}

    def reel_status(self, _token, video_id):
        return {
            "id": video_id,
            "status": {
                "video_status": "published" if self.finished else "processing",
                "uploading_phase": {"status": "complete"},
                "processing_phase": {"status": "complete" if self.finished else "not_started"},
                "publishing_phase": {"status": "complete" if self.finished else "not_started"},
            },
        }


client = Meta()
service = PublishingService(base, client=client, vault=Vault())
service.connect("mock-page-token-long-enough")
assert service.discover() == 1
clip_id = service.public_status()["queue"][0]["id"]
service.approve(clip_id, rights_confirmed=True)
service.publish_now(clip_id)
assert service.run_once()
status = service.public_status()
assert status["counts"]["published"] == 1
assert status["history"][0]["meta_post_id"] == "mock-post"
assert client.uploaded_path.parent == base / 'Output/Queue'
assert not list((base / 'Output/Queue').glob('*.mp4'))

# Exercise both retained audio timing after a later seek and genuinely silent media.
fixture = base / 'tmp' / 'markers.mp4'
subprocess.run([
    'ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i',
    "color=c=black:s=160x90:r=30:d=12,drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='between(t,2,2.4)+between(t,8,8.4)'",
    '-f', 'lavfi', '-i',
    r'aevalsrc=if(between(t\,2.25\,2.65)+between(t\,8.25\,8.65)\,0.8*sin(2*PI*1000*t)\,0):s=48000:d=12',
    '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(fixture)
], check=True)
metadata = _probe_media(fixture)
for start in (0, 6):
    rendered = base / 'tmp' / f'marker-{start}.mp4'
    _render_segment(fixture, rendered, start, 6, metadata)
    assert _probe_media(rendered)['has_audio']
    def analyze(kind, filter_name, pattern):
        log = subprocess.run(['ffmpeg', '-hide_banner', '-i', str(rendered), kind, filter_name, '-f', 'null', '-'], capture_output=True, text=True, check=True).stderr
        return float(re.search(pattern, log).group(1))
    video = analyze('-vf', 'blackdetect=d=0.1:pix_th=0.90', r'black_end:([0-9.]+)')
    audio = analyze('-af', 'silencedetect=noise=-35dB:d=0.1', r'silence_end: ([0-9.]+)')
    assert abs((audio - video) - .25) < .12, (start, video, audio)
silent = base / 'tmp' / 'silent.mp4'
subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', str(fixture), '-an', '-c:v', 'copy', '-t', '4', str(silent)], check=True)
silent_reel = base / 'tmp' / 'silent-reel.mp4'
_render_segment(silent, silent_reel, 0, 4, _probe_media(silent))
assert not _probe_media(silent_reel)['has_audio']
print('Derived Reel tests passed: beginning/later seek markers retain 250 ms offset; silent output has no audio stream.')
PY

AFTER="$(sha256sum "$MASTER" | awk '{print $1}')"
[ "$BEFORE" = "$AFTER" ]
PUBLISHED="$(find "$TEST_ROOT/Output/Published" -maxdepth 1 -type f -name '*.mp4' -print -quit)"
[ -n "$PUBLISHED" ]
[ "$(sha256sum "$PUBLISHED" | awk '{print $1}')" = "$BEFORE" ]
[ -d "$TEST_ROOT/Output/Queue" ] && [ -d "$TEST_ROOT/Output/Failed" ]
[ "$(ffprobe -v error -select_streams v:0 -show_entries stream=codec_name -of csv=p=0 "$PUBLISHED")" = "h264" ]
[ "$(ffprobe -v error -select_streams v:0 -show_entries stream=pix_fmt -of csv=p=0 "$PUBLISHED")" = "yuv420p" ]
[ "$(ffprobe -v error -select_streams v:0 -show_entries stream=width -of csv=p=0 "$PUBLISHED")" = "540" ]
[ "$(ffprobe -v error -select_streams v:0 -show_entries stream=height -of csv=p=0 "$PUBLISHED")" = "960" ]
[ -n "$(ffprobe -v error -select_streams a:0 -show_entries stream=codec_name -of csv=p=0 "$PUBLISHED")" ]
DURATION="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$PUBLISHED")"
awk -v value="$DURATION" 'BEGIN {exit !(value >= 5.5 && value <= 6.5)}'

echo "Facebook publishing smoke test passed with mocked Meta responses; compatible master uploaded intact and derived render sync validated."
