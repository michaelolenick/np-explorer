#!/usr/bin/env python3
"""Cron, 19:05 Central: rebuild the leaderboards the nightly run queued because the quiet hours were over
(loader/boards.py DEFERRED). Waits for another loader's lock; what fails stays queued for tomorrow."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loader.boards import DEFERRED  # noqa: E402


def command(slugs: list[str]) -> list[str]:
    cmd = [sys.executable, "scripts/load.py", "boards"]
    return cmd if "ALL" in slugs else cmd + ["--only", ",".join(dict.fromkeys(slugs))]


def main() -> int:
    slugs = DEFERRED.read_text().split() if DEFERRED.exists() else []
    if not slugs:
        return 0
    for _ in range(150):                                    # up to 5 hours, inside the quiet window
        rc = subprocess.run(command(slugs), cwd=ROOT).returncode
        if rc != 3:                                         # 3 = another loader holds the lock
            break
        time.sleep(120)
    if rc == 0:
        left = DEFERRED.read_text().split()[len(slugs):]    # queued while this ran
        DEFERRED.write_text("".join(s + "\n" for s in left))
    else:
        from app import emergency
        emergency.text("deferred-boards", f"tonight's leaderboard rebuild failed (exit {rc}). The old boards still show; it retries tomorrow. Tell Claude if you get this twice.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
