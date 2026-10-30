#!/usr/bin/env python3
"""Record source-to-output provenance before a completed job is promoted."""
import hashlib
import json
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from UI.provenance import sign


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def source_path(base, source):
    input_dir = base / 'Input'
    if input_dir.is_symlink() or (hasattr(input_dir, 'is_junction') and input_dir.is_junction()):
        raise ValueError('Input root must not be a symlink or junction.')
    root = input_dir.resolve(strict=True)
    absolute = Path(os.path.abspath(source))
    relative = absolute.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink() or (hasattr(current, 'is_junction') and current.is_junction()):
            raise ValueError('Symlink inputs are not eligible for automatic publication.')
    if not current.is_file() or not current.resolve(strict=True).is_relative_to(root):
        raise ValueError('Input is outside the source root.')
    return relative.as_posix(), current


def main():
    base, source = Path(sys.argv[2]), Path(sys.argv[3])
    relative, path = source_path(base, source)
    if sys.argv[1] == 'hash':
        print(digest(path))
        return
    if sys.argv[1] != 'record' or len(sys.argv) != 6:
        raise ValueError('Invalid provenance command.')
    expected, staged = sys.argv[4], Path(sys.argv[5])
    if digest(path) != expected:
        raise ValueError('Source changed during rendering; output was not promoted.')
    clips = sorted(staged.glob('*_Part_*.mp4'))
    if not clips:
        raise ValueError('No clips to record.')
    payload = {'version': 1, 'input_path': relative, 'input_sha256': expected,
               'clips': {clip.name: digest(clip) for clip in clips}}
    payload['signature'] = sign(base, payload, create_key=True)
    destination = staged / '.cartoon-clipper-provenance.json'
    temporary = staged / '.cartoon-clipper-provenance.tmp'
    temporary.write_text(json.dumps(payload, sort_keys=True), encoding='utf-8')
    os.replace(temporary, destination)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, IndexError) as error:
        print(f'Provenance error: {error}', file=sys.stderr)
        sys.exit(1)
