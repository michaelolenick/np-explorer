"""Production entry point: a pool of single-process uvicorn servers, balanced by nginx (2026-12-08).

Why not `uvicorn --workers N`: its workers share ONE listening socket and the busiest worker wins most accepts. On 2026-12-08 one
worker sat at 95% CPU (every request queued behind its GIL) while the other three idled and 77% of the machine was free. And its
supervisor SIGKILLs any worker that misses a 5 s health ping (24 kills in a day, each dropping every request in flight).

Here: N independent uvicorn processes on consecutive ports (base, base+1, ...); nginx (upstream np_explorer, least_conn) sends each
request to the least busy one and retries another if one is down. Port base (8000) stays a real server, so deploy.sh and
scripts/health.py keep working unchanged.

    python -m app.serve --pool 6 --base-port 8000 app.main:app --host 127.0.0.1 --proxy-headers --no-access-log

  - a process that exits is replaced within a second ("np-worker-exit")
  - a process above NP_WORKER_RSS_MB (3500) is restarted gracefully, one at a time ("np-worker-recycle"); they grew to 2.5-3 GB in hours
  - a process that fails 3 liveness checks in a row (GET /about, 45 s timeout, every 15 s) is killed and replaced ("np-worker-kill")
  - SIGHUP (scripts/deploy.sh): rolling restart in two batches, the next batch only after the last one answers; nginx routes around
    the ones that are down, so a deploy drops no requests
  - SIGTERM/SIGINT (systemctl stop): stop all, wait up to 30 s, then kill
Without --pool it runs plain uvicorn, as before.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request

log = logging.getLogger("np.serve")
logging.basicConfig(level=logging.INFO, format="%(message)s")
CHECK_EVERY, CHECK_TIMEOUT, CHECK_FAILS = 15, 45, 3
RSS_MAX_MB = int(os.environ.get("NP_WORKER_RSS_MB", "3500"))      # a process above this is recycled (graceful, one at a time)


def _rss_mb(pid: int) -> int:
    try:
        return int(open(f"/proc/{pid}/statm").read().split()[1]) * 4096 // (1 << 20)
    except Exception:  # noqa: BLE001
        return 0


def _answers(port: int, timeout: float) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/about", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


class Pool:
    def __init__(self, n: int, base: int, args: list[str]) -> None:
        self.n, self.base, self.args = n, base, args
        self.procs: dict[int, subprocess.Popen] = {}
        self.paused: set[int] = set()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.recycle = threading.Lock()

    def spawn(self, i: int) -> None:
        cmd = [sys.executable, "-m", "uvicorn", *self.args, "--port", str(self.base + i)]
        self.procs[i] = subprocess.Popen(cmd)
        log.info("np-worker-start %d port %d pid %d", i, self.base + i, self.procs[i].pid)

    def terminate(self, i: int, grace: float = 30) -> None:
        p = self.procs.get(i)
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(grace)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    def wait_up(self, i: int, seconds: float = 90) -> bool:
        end = time.time() + seconds
        while time.time() < end and not self.stop.is_set():
            if _answers(self.base + i, 10):
                return True
            time.sleep(1)
        return False

    def rolling_restart(self) -> None:
        log.info("np-worker-roll: rolling restart")
        order = list(range(self.n))
        half = max(1, self.n // 2)
        for batch in (order[1:1 + half], [i for i in order if i not in order[1:1 + half]]):
            with self.lock:
                self.paused.update(batch)
            for i in batch:
                self.terminate(i)
            for i in batch:
                self.spawn(i)
            for i in batch:
                self.wait_up(i)
            with self.lock:
                self.paused.difference_update(batch)
        log.info("np-worker-roll: done")

    def watch(self, i: int) -> None:
        fails = 0
        while not self.stop.wait(1 if fails == 0 else CHECK_EVERY / 3):
            with self.lock:
                if i in self.paused:
                    fails = 0
                    continue
            p = self.procs.get(i)
            if p is None or p.poll() is not None:
                if self.stop.is_set():
                    return
                log.warning("np-worker-exit: process %d (port %d) exited with %s; replacing it", i, self.base + i, p.returncode if p else None)
                time.sleep(1)
                self.spawn(i)
                self.wait_up(i)
                fails = 0
                continue
            if int(time.time()) % CHECK_EVERY != i % CHECK_EVERY:
                continue
            if _rss_mb(p.pid) > RSS_MAX_MB and self.recycle.acquire(blocking=False):
                try:
                    log.warning("np-worker-recycle: process %d (port %d) is using %d MB (limit %d); restarting it gracefully", i, self.base + i, _rss_mb(p.pid), RSS_MAX_MB)
                    with self.lock:
                        self.paused.add(i)
                    self.terminate(i)
                    self.spawn(i)
                    self.wait_up(i)
                    with self.lock:
                        self.paused.discard(i)
                finally:
                    self.recycle.release()
                fails = 0
                continue
            if _answers(self.base + i, CHECK_TIMEOUT):
                fails = 0
            else:
                fails += 1
                if fails >= CHECK_FAILS:
                    log.warning("np-worker-kill: process %d (port %d) failed %d liveness checks; killing and replacing it", i, self.base + i, fails)
                    p.kill()
                    p.wait()
                    fails = 0

    def run(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        signal.signal(signal.SIGHUP, lambda *_: threading.Thread(target=self.rolling_restart, daemon=True).start())
        for i in range(self.n):          # all at once: the box has the cores, and a restart should be quick
            self.spawn(i)
        for i in range(self.n):
            threading.Thread(target=self.watch, args=(i,), daemon=True).start()
        self.stop.wait()
        log.info("np-worker-stop: stopping %d processes", self.n)
        for p in self.procs.values():
            if p.poll() is None:
                p.terminate()
        end = time.time() + 30
        for p in self.procs.values():
            try:
                p.wait(max(0.1, end - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()
        return 0


def main() -> int:
    argv = sys.argv[1:]
    if "--pool" not in argv:
        import uvicorn
        sys.argv[0] = "uvicorn"
        uvicorn.main()
        return 0
    n = int(argv.pop(argv.index("--pool") + 1)); argv.remove("--pool")
    base = int(argv.pop(argv.index("--base-port") + 1)) if "--base-port" in argv else 8000
    if "--base-port" in argv:
        argv.remove("--base-port")
    return Pool(n, base, argv).run()


if __name__ == "__main__":
    raise SystemExit(main())
