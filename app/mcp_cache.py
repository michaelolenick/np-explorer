"""Cached MCP results (owner, 2026-12-23: "don't keep querying the DB if asked the same thing again and again").

The answers to the read-only tools are public data, the same for every account, so each is kept: in memory (the last
few hundred per process) and in the private blob container (prefix mcp-cache/, app/blobfiles.py), where every process
finds it without touching the database. Results with figures live no longer than the freshness gate's own publishing
window (insights.CLEAR_HOURS, 6 hours); names and lists live a day. A privacy removal changes every key at once.
scripts/mcp_cache_refresh.py renews the popular ones when the site is quiet.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from app import blobfiles, db

log = logging.getLogger("np.mcp.cache")

VERSION = "2"                                   # change when a result's shape changes
TOOL_VERSION = {"search": "3", "search_dataset": "3", "get_entity": "2", "list_datasets": "2"}   # change when one tool's answers change (ranking, 2026-12-25)
HOUR = 3600
TTL = {"search": 24 * HOUR, "search_dataset": 24 * HOUR, "list_datasets": 24 * HOUR, "list_leaderboards": 24 * HOUR,
       "get_links": 24 * HOUR, "get_person": 6 * HOUR, "get_organization": 6 * HOUR, "get_entity": 6 * HOUR,
       "follow_the_money": 6 * HOUR, "find_funders": 6 * HOUR, "get_leaderboard": 6 * HOUR, "get_area": 6 * HOUR}
UNCHECKED_TTL = 15 * 60                         # a source couldn't be asked: try again soon
MEMORY_ITEMS = 300
MAX_BYTES = 2_000_000

SCHEMA = """CREATE TABLE IF NOT EXISTS mcp_cache (key text PRIMARY KEY, tool text NOT NULL, args jsonb NOT NULL,
    hits bigint NOT NULL DEFAULT 0, stored timestamptz NOT NULL DEFAULT now(), last_hit timestamptz NOT NULL DEFAULT now())"""

_memory: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_hits: dict[str, int] = {}
_flushed = time.time()
_lock = threading.Lock()
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcpcache")
_removals: dict = {"at": 0.0, "v": ""}


def _removal_version() -> str:
    if time.time() - _removals["at"] > 60:
        from app import suppress
        rx = suppress.pattern()
        text = (rx.pattern if rx else "") + repr([sorted(x) for x in suppress._entries()])
        _removals.update(at=time.time(), v=hashlib.sha256(text.encode()).hexdigest()[:12])
    return _removals["v"]


def key(tool: str, args: dict) -> str:
    raw = json.dumps([VERSION + TOOL_VERSION.get(tool, ""), _removal_version(), tool, args], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _path(k: str) -> str:
    return f"mcp-cache/{k[:2]}/{k}.json"


def _remember(k: str, expires: float, data: dict) -> None:
    with _lock:
        _memory[k] = (expires, data)
        _memory.move_to_end(k)
        while len(_memory) > MEMORY_ITEMS:
            _memory.popitem(last=False)


def get(tool: str, args: dict) -> dict | None:
    if tool not in TTL:
        return None
    try:
        k = key(tool, args)
        with _lock:
            hit = _memory.get(k)
        if not hit:
            entry = json.loads(b"".join(blobfiles.stream(_path(k))))
            hit = (entry["expires"], entry["data"])
        if hit[0] < time.time():
            return None
        _remember(k, *hit)
        _count(k, tool, args)
        return hit[1]
    except Exception:  # noqa: BLE001 - not cached (or the bucket is unreachable): work it out
        return None


def put(tool: str, args: dict, data: dict) -> None:
    if tool not in TTL:
        return
    try:
        k, text = key(tool, args), json.dumps(data, default=str)
        if len(text) > MAX_BYTES:
            return
        expires = time.time() + (UNCHECKED_TTL if "could not check" in text else TTL[tool])
        _remember(k, expires, data)
        _writer.submit(_store, k, tool, args, json.dumps({"expires": expires, "data": data}, default=str).encode())
    except Exception:  # noqa: BLE001
        log.exception("mcp cache put")


def _store(k: str, tool: str, args: dict, body: bytes) -> None:
    try:
        blobfiles.put(_path(k), io.BytesIO(body), "application/json", len(body))
        from psycopg.types.json import Jsonb
        with db.conn() as conn:
            conn.execute(SCHEMA)
            conn.execute("""INSERT INTO mcp_cache (key, tool, args) VALUES (%s, %s, %s)
                            ON CONFLICT (key) DO UPDATE SET stored = now()""", (k, tool, Jsonb(args)))
    except Exception:  # noqa: BLE001
        log.exception("mcp cache store")


def _count(k: str, tool: str, args: dict) -> None:
    """Hits are saved in a batch, at most once a minute."""
    global _flushed
    with _lock:
        _hits[k] = _hits.get(k, 0) + 1
        if time.time() - _flushed < 60:
            return
        batch, _flushed = list(_hits.items()), time.time()
        _hits.clear()
    _writer.submit(_flush, batch)


def _flush(batch: list[tuple[str, int]]) -> None:
    try:
        with db.conn() as conn:
            conn.execute(SCHEMA)
            conn.execute("""UPDATE mcp_cache c SET hits = c.hits + b.n, last_hit = now()
                            FROM unnest(%s::text[], %s::int[]) AS b(key, n) WHERE c.key = b.key""",
                         ([k for k, _ in batch], [n for _, n in batch]))
    except Exception:  # noqa: BLE001
        log.exception("mcp cache hits")


def clear_memory() -> None:
    with _lock:
        _memory.clear()
