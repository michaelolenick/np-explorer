"""A small in-memory LRU cache with a time limit and a memory budget, per worker process.

Repeated identical searches and person pages within a minute are answered from
memory instead of the database.

2026-12-08: the caches were bounded by entry count only (1,024 to 8,192 entries each, 66 caches, entries of 50 to 190 KB) and an
expired entry was never removed, so every cache sat at its cap for good and a worker grew to 2.5-3 GB in hours (measured: 80% of
a fresh worker's growth was these caches). Now:
  - an entry's size is estimated by sampling (the first insert, then every 8th), kept as a running average per cache;
  - a sweeper thread, every 20 s, drops expired entries and, if the estimated total is over NP_CACHE_BUDGET_MB (default 300) per
    process, trims the least recently used entries of every cache in proportion until it fits.
A trimmed entry is only a cache miss: the page is computed again. NP_CACHE_STATS=<file> logs per-cache sizes every 30 s.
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
BUDGET_MB = float(os.environ.get("NP_CACHE_BUDGET_MB", "300"))
SWEEP_EVERY = 20
SAMPLE_EVERY = 8
MIN_KEEP = 16

_registry: list[dict] = []     # one dict per ttl_lru cache in this process: name, store, lock, maxsize, ttl, meta


def _deep(o, seen: set, depth: int = 0) -> int:
    """Approximate bytes held by an object (containers followed up to 8 levels)."""
    if id(o) in seen or depth > 8:
        return 0
    seen.add(id(o))
    try:
        n = sys.getsizeof(o, 0)
        if isinstance(o, dict):
            n += sum(_deep(k, seen, depth + 1) + _deep(v, seen, depth + 1) for k, v in o.items())
        elif isinstance(o, (list, tuple, set, frozenset)):
            n += sum(_deep(i, seen, depth + 1) for i in o)
        elif hasattr(o, "__dict__"):
            n += _deep(vars(o), seen, depth + 1)
        return n
    except Exception:  # noqa: BLE001 - a size estimate must never break a page
        return 0


def ttl_lru(ttl: float = TTL, maxsize: int = MAX_ENTRIES):
    def wrap(fn):
        store: OrderedDict = OrderedDict()
        lock = threading.Lock()
        meta = {"avg": 0.0, "inserts": 0}
        _registry.append({"name": f"{fn.__module__}.{fn.__qualname__}", "store": store, "lock": lock, "maxsize": maxsize,
                          "ttl": ttl, "meta": meta})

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
            meta["inserts"] += 1
            if meta["inserts"] % SAMPLE_EVERY == 1:
                size = _deep(value, set())
                meta["avg"] = size if not meta["avg"] else 0.8 * meta["avg"] + 0.2 * size
            with lock:
                store[key] = (now, value)
                store.move_to_end(key)
                while len(store) > maxsize:
                    store.popitem(last=False)
            return value

        cached.cache_clear = store.clear
        return cached
    return wrap


def sweep(budget_mb: float | None = None) -> dict:
    """Drop expired entries; then, if the estimated total is over the budget, trim every cache's oldest entries in proportion."""
    budget = (BUDGET_MB if budget_mb is None else budget_mb) * (1 << 20)
    now = time.monotonic()
    expired = trimmed = 0
    total = 0.0
    for c in _registry:
        with c["lock"]:
            store = c["store"]
            dead = [k for k, v in store.items() if now - v[0] >= c["ttl"]]
            for k in dead:
                del store[k]
            expired += len(dead)
            total += len(store) * c["meta"]["avg"]
    if total > budget:
        f = budget / total
        for c in _registry:
            with c["lock"]:
                store = c["store"]
                target = max(MIN_KEEP, int(len(store) * f))
                while len(store) > target:
                    store.popitem(last=False)
                    trimmed += 1
    return {"expired": expired, "trimmed": trimmed, "est_mb": round(total / (1 << 20), 1)}


def cache_report() -> list[dict]:
    """Per cache: entries, limit, average entry size and estimated megabytes, largest first."""
    out = []
    for c in _registry:
        n = len(c["store"])
        if n:
            avg = c["meta"]["avg"]
            out.append({"name": c["name"], "n": n, "max": c["maxsize"], "avg_kb": round(avg / 1024, 1), "est_mb": round(avg * n / (1 << 20), 1)})
    return sorted(out, key=lambda r: -r["est_mb"])


def _rss_mb() -> int:
    try:
        return int(open("/proc/self/statm").read().split()[1]) * 4096 // (1 << 20)
    except Exception:  # noqa: BLE001
        return 0


def _sweep_loop() -> None:
    while True:
        time.sleep(SWEEP_EVERY)
        try:
            sweep()
        except Exception:  # noqa: BLE001
            pass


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


threading.Thread(target=_sweep_loop, daemon=True, name="np-cache-sweep").start()
if os.environ.get("NP_CACHE_STATS"):      # off unless set: appends a line every 30 s to that file
    threading.Thread(target=_stats_loop, args=(os.environ["NP_CACHE_STATS"], 30), daemon=True).start()
