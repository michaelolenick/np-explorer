"""The MCP server's tables, limits and usage log (owner, 2026-12-23).

Limits are settings an admin can change at /admin/mcp (app/mcp_admin.py). Each has a default and a hard ceiling: no
setting can lift a limit past its ceiling, and no setting turns throttling off. Counters live in the database because
prod runs several worker processes. Overload (the site's waiting room is on, or the machine's load is high) refuses
calls whatever the settings say.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
import time
from pathlib import Path

from app import db

log = logging.getLogger("np.mcp")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS user_passwords (user_id integer PRIMARY KEY, pw_hash text NOT NULL,
       updated timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS account_email_tokens (token_hash text PRIMARY KEY, email text NOT NULL, purpose text NOT NULL,
       pw_hash text, request_id text, expires_at timestamptz NOT NULL, used_at timestamptz)""",
    """CREATE TABLE IF NOT EXISTS mcp_clients (client_id text PRIMARY KEY, name text, redirect_uris jsonb NOT NULL,
       created timestamptz NOT NULL DEFAULT now(), ip text)""",
    """CREATE TABLE IF NOT EXISTS mcp_auth_requests (id text PRIMARY KEY, client_id text NOT NULL, redirect_uri text NOT NULL,
       state text, challenge text NOT NULL, resource text, user_id integer, browser_hash text NOT NULL,
       created timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS mcp_codes (code_hash text PRIMARY KEY, client_id text NOT NULL, user_id integer NOT NULL,
       redirect_uri text NOT NULL, challenge text NOT NULL, expires_at timestamptz NOT NULL, used_at timestamptz)""",
    """CREATE TABLE IF NOT EXISTS mcp_tokens (token_hash text PRIMARY KEY, kind text NOT NULL, client_id text NOT NULL,
       user_id integer NOT NULL, family text NOT NULL, expires_at timestamptz NOT NULL, revoked_at timestamptz,
       created timestamptz NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS mcp_tokens_family ON mcp_tokens (family)",
    """CREATE TABLE IF NOT EXISTS mcp_calls (id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), user_id integer,
       client_id text, tool text, args text, status text NOT NULL, ms integer)""",
    "CREATE INDEX IF NOT EXISTS mcp_calls_at ON mcp_calls (at)",
    "CREATE INDEX IF NOT EXISTS mcp_calls_user ON mcp_calls (user_id, at)",
    "CREATE TABLE IF NOT EXISTS mcp_settings (key text PRIMARY KEY, value text NOT NULL, updated_by text, updated timestamptz NOT NULL DEFAULT now())",
    "CREATE TABLE IF NOT EXISTS mcp_counters (key text NOT NULL, window_start bigint NOT NULL, n integer NOT NULL, PRIMARY KEY (key, window_start))",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS alliance boolean NOT NULL DEFAULT false",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS alliance_at timestamptz",
    "CREATE TABLE IF NOT EXISTS mcp_blocked (user_id integer PRIMARY KEY, blocked_by text, at timestamptz NOT NULL DEFAULT now())",
]
_ready = False


def ensure(conn) -> None:
    global _ready
    if not _ready:
        for statement in SCHEMA:
            conn.execute(statement)
        _ready = True


# key: (default, ceiling, label)
LIMITS = {
    "user_per_minute": (30, 120, "Tool calls per account per minute"),
    "user_per_day": (500, 5000, "Tool calls per account per day"),
    "global_per_minute": (240, 900, "Tool calls per minute, all accounts together"),
    "global_per_day": (50000, 300000, "Tool calls per day, all accounts together"),
    "concurrent_per_worker": (2, 4, "Tool calls running at once, per server process (6 processes)"),
    "ask_per_user_day": (30, 200, "Plain-English questions per account per day"),
    "deep_per_user_day": (5, 40, "Deep queries per account per day"),
    "deep_dollars_day": (10, 50, "Deep query model spend per day, all accounts (dollars)"),
    "signups_per_day": (200, 1000, "New password accounts per day"),
}
TEXT_SETTINGS = {"newsletter_url": "Newsletter (Substack) address", "admin_emails": "MCP admins (emails, comma separated)"}
_cache: dict = {"at": 0.0, "values": {}}


def settings() -> dict:
    if time.time() - _cache["at"] > 20:
        with db.conn() as conn:
            ensure(conn)
            _cache.update(at=time.time(), values={r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM mcp_settings").fetchall()})
    return _cache["values"]


def limit(key: str) -> int:
    default, ceiling, _ = LIMITS[key]
    try:
        value = int(settings().get(key, default))
    except (ValueError, TypeError):
        value = default
    except Exception:  # noqa: BLE001 - settings unreadable: the default still throttles
        value = default
    return max(0, min(value, ceiling))


def text_setting(key: str) -> str:
    try:
        return settings().get(key) or os.environ.get("MCP_" + key.upper(), "")
    except Exception:  # noqa: BLE001
        return ""


def admin_emails() -> set[str]:
    return {e.strip().lower() for e in text_setting("admin_emails").split(",") if "@" in e}


def save(key: str, value: str, who: str) -> None:
    with db.conn() as conn:
        ensure(conn)
        conn.execute("""INSERT INTO mcp_settings (key, value, updated_by) VALUES (%s, %s, %s)
                        ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_by = excluded.updated_by, updated = now()""",
                     (key, value, who))
    _cache["at"] = 0.0


def count(key: str, seconds: int, add: int = 1) -> int:
    """Add to the counter for the current window and return its total."""
    window = int(time.time() // seconds) * seconds
    with db.conn() as conn:
        ensure(conn)
        return conn.execute("""INSERT INTO mcp_counters (key, window_start, n) VALUES (%s, %s, %s)
                               ON CONFLICT (key, window_start) DO UPDATE SET n = mcp_counters.n + excluded.n RETURNING n""",
                            (f"{key}:{seconds}", window, add)).fetchone()["n"]


def over(key: str, seconds: int, most: int) -> bool:
    return count(key, seconds) > most


class Throttled(Exception):
    def __init__(self, message: str, retry_after: int = 30) -> None:
        super().__init__(message)
        self.retry_after = retry_after


WAITROOM_FLAG = Path(os.environ.get("NP_WR_RUN_DIR", "/run/np-waitroom")) / "on"
MAX_LOAD_PER_CPU = 2.0


def overloaded() -> bool:
    try:
        return WAITROOM_FLAG.exists() or os.getloadavg()[0] / (os.cpu_count() or 1) > MAX_LOAD_PER_CPU
    except OSError:
        return False


_running = 0
_lock = threading.Lock()


class slot:
    """One running tool call: refused when the server is overloaded or this process already runs its share."""

    def __enter__(self):
        global _running
        if overloaded():
            raise Throttled("FURP is very busy right now. Try again in a few minutes.", 120)
        with _lock:
            if _running >= max(1, limit("concurrent_per_worker")):
                raise Throttled("FURP is busy with other requests. Try again in a few seconds.", 5)
            _running += 1
        return self

    def __exit__(self, *a):
        global _running
        with _lock:
            _running -= 1


def check_call(user_id: int) -> None:
    """The per-account and overall limits, before any tool runs."""
    if over(f"u{user_id}", 60, limit("user_per_minute")):
        raise Throttled(f"Limit reached: {limit('user_per_minute')} calls a minute per account. Wait a minute.", 60)
    if over(f"u{user_id}", 86400, limit("user_per_day")):
        raise Throttled(f"Limit reached: {limit('user_per_day')} calls a day per account. It resets at midnight UTC.", 3600)
    if over("all", 60, limit("global_per_minute")) or over("all", 86400, limit("global_per_day")):
        raise Throttled("FURP's connector is at its overall limit. Try again shortly.", 60)


def record(user_id, client_id, tool: str, args, status: str, ms: int) -> None:
    try:
        with db.conn() as conn:
            ensure(conn)
            conn.execute("INSERT INTO mcp_calls (user_id, client_id, tool, args, status, ms) VALUES (%s,%s,%s,%s,%s,%s)",
                         (user_id, client_id, tool[:60], json.dumps(args, default=str)[:600], status[:40], ms))
    except Exception:  # noqa: BLE001 - logging never fails a call
        log.exception("mcp usage not recorded")


def blocked(conn, user_id: int) -> bool:
    ensure(conn)
    return bool(conn.execute("SELECT 1 FROM mcp_blocked WHERE user_id = %s", (user_id,)).fetchone())


def today_utc() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()
