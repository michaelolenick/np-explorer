"""Production entry point: uvicorn, with a longer worker health-check window (2026-12-08).

uvicorn's multi-worker supervisor pings every worker and SIGKILLs one that has not answered within 5 seconds ("process is
hung, kill it", then "Child process died"). Under a crawler flood a busy but healthy worker misses that window, and every request
it was serving is dropped: 24 worker kills in one day, each one a burst of 502/503. The window is now NP_WORKER_PING_SECONDS
(default 30): a truly hung worker is still killed and replaced, a merely busy one is left to finish its requests.
Every kill is logged as "np-worker-kill" for scripts/worker_watch.py, which emails the owner.

    python -m app.serve app.main:app --host 127.0.0.1 --port 8000 --workers 6 ...      (same arguments as the uvicorn command)
"""
from __future__ import annotations

import logging
import os
import sys
import time

from uvicorn.supervisors import multiprocess as _mp

PING_SECONDS = float(os.environ.get("NP_WORKER_PING_SECONDS", "30"))
_log = logging.getLogger("uvicorn.error")
_orig_is_alive = _mp.Process.is_alive


def _is_alive(self, timeout: float = PING_SECONDS) -> bool:
    t0 = time.monotonic()
    ok = _orig_is_alive(self, timeout)
    if not ok:
        _log.warning("np-worker-kill: worker %s did not answer a health ping within %.0fs (waited %.1fs): killing and replacing it",
                     self.pid, timeout, time.monotonic() - t0)
    return ok


_mp.Process.is_alive = _is_alive

if __name__ == "__main__":
    import uvicorn
    sys.argv[0] = "uvicorn"
    uvicorn.main()
