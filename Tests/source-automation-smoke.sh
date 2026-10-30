#!/bin/bash
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d)"
WATCH_PID=""
cleanup() {
  if [ -n "$WATCH_PID" ]; then kill "$WATCH_PID" 2>/dev/null || true; wait "$WATCH_PID" 2>/dev/null || true; fi
  rm -rf -- "$TEST_ROOT"
}
trap cleanup EXIT
mkdir -p "$TEST_ROOT/Input/Owned/Nested" "$TEST_ROOT/Config" "$TEST_ROOT/Output" "$TEST_ROOT/Processed" "$TEST_ROOT/Status" "$TEST_ROOT/tmp"
printf 'outside input' > "$TEST_ROOT/outside.mp4"
if CARTOON_CLIPPER_BASE="$TEST_ROOT" CARTOON_CLIPPER_SCRIPTS="$ROOT/Scripts" bash "$ROOT/Scripts/clip-episode.sh" "$TEST_ROOT/outside.mp4" 120 0 0 1 360 640 >"$TEST_ROOT/rejected.log" 2>&1; then
  echo 'External input was unexpectedly accepted.' >&2
  exit 1
fi
grep -q 'Input must be a regular, non-symlink file under Input' "$TEST_ROOT/rejected.log"
[ -z "$(find "$TEST_ROOT/Output" -type f -print -quit)" ]
cat > "$TEST_ROOT/Config/processing.conf" <<'EOF'
exclude_theme=0
exclude_credits=0
clip_length=120
vertical_render=1
output_width=360
output_height=640
EOF
ffmpeg -y -hide_banner -loglevel error -f lavfi -i 'testsrc2=size=160x90:rate=25:duration=6' -c:v libx264 -pix_fmt yuv420p "$TEST_ROOT/Input/Owned/Nested/Episode.mp4"
BEFORE="$(sha256sum "$TEST_ROOT/Input/Owned/Nested/Episode.mp4" | cut -d' ' -f1)"
python - "$TEST_ROOT" "$ROOT" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0,sys.argv[2])
from UI.facebook_publishing import PublishingService
PublishingService(Path(sys.argv[1])).set_automation_paused(True)
PY
CARTOON_CLIPPER_BASE="$TEST_ROOT" CARTOON_CLIPPER_SCRIPTS="$ROOT/Scripts" bash "$ROOT/Scripts/watch-input.sh" > "$TEST_ROOT/watch-test.log" 2>&1 &
WATCH_PID=$!
sleep 3
! find "$TEST_ROOT/Processed" -name '*.done' -print -quit | grep -q .
python - "$TEST_ROOT" "$ROOT" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0,sys.argv[2])
from UI.facebook_publishing import PublishingService
PublishingService(Path(sys.argv[1])).set_automation_paused(False)
PY
for _ in $(seq 1 45); do
  if find "$TEST_ROOT/Processed" -name '*.done' -print -quit | grep -q .; then break; fi
  sleep 1
done
find "$TEST_ROOT/Processed" -name '*.done' -print -quit | grep -q .
kill "$WATCH_PID" 2>/dev/null || true
wait "$WATCH_PID" 2>/dev/null || true
WATCH_PID=""
python - "$TEST_ROOT" "$ROOT" <<'PY'
import sys
from pathlib import Path
base = Path(sys.argv[1]); sys.path.insert(0,sys.argv[2])
from UI.facebook_publishing import PublishingService
from Tests.test_facebook_publishing import FakeMetaClient, FakeVault
client=FakeMetaClient()
vault=FakeVault(); clock=[1800000000]
service=PublishingService(base,client=client,vault=vault,now=lambda:clock[0])
service.source_auth.create(name='Owned videos',scope='folder',path='Owned',rights_basis='original',reference='Personal recording',authorized_by='Owner',authorized_date='2020-01-01',recursive=True,auto_publish=True)
service.set_publishing_mode('approved_sources')
assert service.discover()==1
clip=service.public_status()['queue'][0]
assert clip['approved'] and clip['approval_kind']=='source' and clip['origin_path']=='Owned/Nested/Episode.mp4'
assert service.public_status()['settings']['auto_enabled'] is False
assert not service.run_once()
assert (client.starts,client.uploads,client.finishes)==(0,0,0)
service.connect('mock-page-token-long-enough')
service.update_settings(auto_enabled=True,paused=False,frequency_seconds=900)
clock[0]+=901
assert service.run_once()
assert service.public_status()['counts']['published']==1
assert (client.starts,client.uploads,client.finishes)==(1,1,1)
restarted=PublishingService(base,client=client,vault=vault,now=lambda:clock[0])
assert not restarted.run_once()
assert (client.starts,client.uploads,client.finishes)==(1,1,1)
print('Nested watcher through mocked scheduled publication passed; restart did not duplicate.')
PY
AFTER="$(sha256sum "$TEST_ROOT/Input/Owned/Nested/Episode.mp4" | cut -d' ' -f1)"
[ "$BEFORE" = "$AFTER" ]
