"""A small in-memory LRU cache with a time limit, per worker process.

Repeated identical searches and person pages within a minute are answered from
memory instead of the database.
"""

from __future__ import annotations

import functools
import json
import os
import sys
import threading
import time
from collections import OrderedDict

TTL = 60
MAX_ENTRIES = 1024


_registry: list = []     # (name, store, lock, maxsize) of every ttl_lru cache in this process, for cache_report()


def ttl_lru(ttl: float = TTL, maxsize: int = MAX_ENTRIES):
    def wrap(fn):
        store: OrderedDict = OrderedDict()
        lock = threading.Lock()
        _registry.append((f"{fn.__module__}.{fn.__qualname__}", store, lock, maxsize))

        @functools.wraps(fn)
        def cached(*args, **kwargs):
            key = (args, tuple(sorted(kwargs.items())))
            now = time.monotonic()
            with lock:
                hit = store.get(key)
                if hit and now - hit[0] < ttl:
                    store.move_to_end(key)
                    return hit[1]
            value = fn(*args, **kwargs)
            with lock:
                store[key] = (now, value)
                store.move_to_end(key)
                while len(store) > maxsize:
                    store.popitem(last=False)
            return value

        cached.cache_clear = store.clear
        return cached
    return wrap


# --- memory accounting (2026-12-08): the caches are bounded by entry count, not size; this measures what they really hold -------------

def _deep(o, seen: set, depth: int = 0) -> int:
    if id(o) in seen or depth > 8:
        return 0
    seen.add(id(o))
    n = sys.getsizeof(o, 0)
    if isinstance(o, dict):
        n += sum(_deep(k, seen, depth + 1) + _deep(v, seen, depth + 1) for k, v in o.items())
    elif isinstance(o, (list, tuple, set, frozenset)):
        n += sum(_deep(i, seen, depth + 1) for i in o)
    elif hasattr(o, "__dict__"):
        n += _deep(vars(o), seen, depth + 1)
    return n


def cache_report(sample: int = 12) -> list[dict]:
    """Per cache: entries, limit and estimated megabytes (average size of an even sample of entries times the count)."""
    out = []
    for name, store, lock, maxsize in _registry:
        with lock:
            n = len(store)
            vals = list(store.values())
        if not n:
            continue
        step = max(1, len(vals) // sample)
        picks = vals[::step][:sample]
        avg = sum(_deep(v[1], set()) for v in picks) / len(picks)
        out.append({"name": name, "n": n, "max": maxsize, "avg_kb": round(avg / 1024, 1), "est_mb": round(avg * n / (1 << 20), 1)})
    return sorted(out, key=lambda r: -r["est_mb"])


def _rss_mb() -> int:
    try:
        return int(open("/proc/self/statm").read().split()[1]) * 4096 // (1 << 20)
    except Exception:  # noqa: BLE001
        return 0


def _stats_loop(path: str, every: float) -> None:
    while True:
        time.sleep(every)
        try:
            rep = cache_report()
            with open(path, "a") as f:
                f.write(json.dumps({"t": int(time.time()), "pid": os.getpid(), "rss_mb": _rss_mb(), "caches_est_mb": round(sum(r["est_mb"] for r in rep), 1),
                                    "top": rep[:6]}) + "\n")
        except Exception:  # noqa: BLE001
            pass


if os.environ.get("NP_CACHE_STATS"):      # off unless set: appends a line every 30 s to that file
    threading.Thread(target=_stats_loop, args=(os.environ["NP_CACHE_STATS"], 30), daemon=True).start()
