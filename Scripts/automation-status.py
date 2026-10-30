#!/usr/bin/env python3
"""Exit zero only when the processing watcher may take another job."""
import sqlite3
import sys
from pathlib import Path

path = Path(sys.argv[1])
if not path.exists():
    sys.exit(0)  # Legacy/fresh installations retain the existing watcher behavior.
try:
    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5) as db:
        columns = {row[1] for row in db.execute('PRAGMA table_info(publishing_settings)')}
        if 'automation_paused' not in columns:
            sys.exit(0)
        row = db.execute('SELECT automation_paused FROM publishing_settings WHERE id=1').fetchone()
        sys.exit(1 if not row or row[0] else 0)
except (sqlite3.Error, OSError):
    sys.exit(1)
