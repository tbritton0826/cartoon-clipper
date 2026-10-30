#!/usr/bin/env python3
"""Serialize the start of a watcher job with automation-pause changes."""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

base = Path(sys.argv[1])
lock_path = base / 'Config' / 'facebook-authorization.lock'
lock_path.parent.mkdir(parents=True, exist_ok=True)
with lock_path.open('a+b') as lock:
    if os.name == 'nt':
        import msvcrt
        if os.fstat(lock.fileno()).st_size == 0:
            lock.write(b'0'); lock.flush()
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        path = base / 'Config' / 'publishing.db'
        if path.exists():
            try:
                with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5) as db:
                    columns = {row[1] for row in db.execute('PRAGMA table_info(publishing_settings)')}
                    if 'automation_paused' in columns:
                        row = db.execute('SELECT automation_paused FROM publishing_settings WHERE id=1').fetchone()
                        if not row or row[0]: sys.exit(3)
            except (sqlite3.Error, OSError):
                sys.exit(3)
        process = subprocess.Popen(['bash', *sys.argv[2:]])
    finally:
        if os.name == 'nt':
            lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_UN)
sys.exit(process.wait())
