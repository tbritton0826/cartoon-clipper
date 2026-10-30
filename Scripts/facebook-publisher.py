#!/usr/bin/env python3

from __future__ import annotations

import os
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from UI.facebook_publishing import run_publisher_forever  # noqa: E402


if __name__ == "__main__":
    run_publisher_forever(Path(os.environ.get("CARTOON_CLIPPER_BASE", "/data")))
