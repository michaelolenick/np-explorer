"""Database helpers for the loader (psycopg 3, COPY for bulk writes)."""

from __future__ import annotations

import psycopg

from app.config import DATABASE_URL


def connect(autocommit: bool = False) -> psycopg.Connection:
    conn = psycopg.connect(DATABASE_URL, autocommit=autocommit, application_name="np-loader")
    return conn


def copy_rows(cur: psycopg.Cursor, table: str, columns: list[str], rows) -> int:
    n = 0
    with cur.copy(f"COPY {table} ({', '.join(columns)}) FROM STDIN") as cp:
        for row in rows:
            cp.write_row(row)
            n += 1
    return n


def has_extension(conn: psycopg.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM pg_extension WHERE extname = %s", (name,)).fetchone() is not None


def progress(conn, file: str, status: str, *, kind: str | None = None, year: int | None = None,
             rows: int | None = None, error: str | None = None) -> None:
    """Upsert a loader_progress row. 'running' stamps started, terminal states stamp finished."""
    conn.execute(
        """
        INSERT INTO loader_progress (file, kind, year, status, rows, started, finished, error)
        VALUES (%(file)s, %(kind)s, %(year)s, %(status)s, %(rows)s,
                CASE WHEN %(status)s = 'running' THEN clock_timestamp() END,
                CASE WHEN %(status)s <> 'running' THEN clock_timestamp() END, %(error)s)
        ON CONFLICT (file) DO UPDATE SET
            kind = coalesce(EXCLUDED.kind, loader_progress.kind),
            year = coalesce(EXCLUDED.year, loader_progress.year),
            status = EXCLUDED.status,
            rows = coalesce(EXCLUDED.rows, loader_progress.rows),
            started = CASE WHEN EXCLUDED.status = 'running' THEN clock_timestamp() ELSE loader_progress.started END,
            finished = CASE WHEN EXCLUDED.status <> 'running' THEN clock_timestamp() ELSE NULL END,
            error = EXCLUDED.error
        """,
        dict(file=file, kind=kind, year=year, status=status, rows=rows, error=error),
    )


def status_of(conn, file: str) -> str | None:
    row = conn.execute("SELECT status FROM loader_progress WHERE file = %s", (file,)).fetchone()
    return row[0] if row else None


def merge_table(conn: psycopg.Connection, name: str, key: str) -> tuple[int, int]:
    """Replace the rows of `name` with those of `name`_new by writing only the differences, in the caller's transaction, then drop
    `name`_new. Unlike swap_table's TRUNCATE, page queries are never blocked: they read the old rows until the commit (2026-12-24:
    the nightly refills hung the organization pages). `key` is the primary key, comma separated. Returns (removed, written)."""
    def columns(t):
        return [r[0] for r in conn.execute("""SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0
                                              AND NOT attisdropped ORDER BY attnum""", (t,)).fetchall()]
    if conn.execute("SELECT to_regclass(%s) IS NULL", (name,)).fetchone()[0] or set(columns(name)) != set(columns(f"{name}_new")):
        swap_table(conn, name)                      # the first build, or a build with new columns
        return 0, 0
    keys = [k.strip() for k in key.split(",")]
    cols = columns(f"{name}_new")
    rest = [c for c in cols if c not in keys]
    match = " AND ".join(f"n.{k} = t.{k}" for k in keys)
    conn.execute(f"ANALYZE {name}_new")
    gone = conn.execute(f"DELETE FROM {name} t WHERE NOT EXISTS (SELECT 1 FROM {name}_new n WHERE {match})").rowcount
    put = conn.execute(f"""
        INSERT INTO {name} ({", ".join(cols)}) SELECT {", ".join("n." + c for c in cols)} FROM {name}_new n LEFT JOIN {name} t ON {match}
        WHERE t.{keys[0]} IS NULL OR ({", ".join("t." + c for c in rest)}) IS DISTINCT FROM ({", ".join("n." + c for c in rest)})
        ON CONFLICT ({", ".join(keys)}) DO UPDATE SET {", ".join(f"{c} = excluded.{c}" for c in rest)}""").rowcount
    conn.execute(f"DROP TABLE {name}_new")
    return gone, put


def only_one(name: str):
    """A connection holding the job's lock until it closes, or None when the job already runs (on this server or the other: they share the
    database). A catch-up started by hand and the nightly run must not load the same files at once."""
    conn = connect()
    if conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (f"job:{name}",)).fetchone()[0]:
        conn.commit()
        return conn
    conn.close()
    return None


def swap_table(conn: psycopg.Connection, name: str) -> None:
    """Replace table `name` with `name`_new. When `name` exists its rows are replaced in place (TRUNCATE and
    INSERT in this transaction), so views that depend on it, such as leaderboard materialized views, survive;
    otherwise `name`_new is renamed (with its indexes)."""
    exists = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]
    if exists:
        # Columns the new build added are added to the live table first; rows are copied by column name, so a
        # column added in the middle of the new table doesn't shift the rest (2026-10-22).
        cols = conn.execute("""SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a
                               WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
                               ORDER BY a.attnum""", (f"{name}_new",)).fetchall()
        have = {r[0] for r in conn.execute("""SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass
                                              AND attnum > 0 AND NOT attisdropped""", (name,)).fetchall()}
        for col, typ in cols:
            if col not in have:
                conn.execute(f'ALTER TABLE {name} ADD COLUMN "{col}" {typ}')
        names = ", ".join(f'"{c}"' for c, _ in cols)
        # TRUNCATE needs an exclusive lock and queues behind every running read; while it waits, every page query on the table
        # queues behind IT, and the site hangs (2026-12-08, xlinks: 8 of 8 workers killed). So wait for the lock in short tries
        # (3 s each, in a savepoint, so a miss costs the site at most 3 s) and try again every 10 s for up to 15 minutes;
        # a rebuild that took hours is not thrown away because one long read was running at the moment it finished.
        import time
        for attempt in range(90):
            try:
                with conn.transaction():
                    conn.execute("SET LOCAL lock_timeout = '3s'")
                    conn.execute(f"TRUNCATE {name}")
                break
            except psycopg.errors.LockNotAvailable:
                if attempt == 89:
                    raise
                time.sleep(10)
        conn.execute("SET LOCAL lock_timeout = 0")
        conn.execute(f"INSERT INTO {name} ({names}) SELECT {names} FROM {name}_new")
        conn.execute(f"DROP TABLE {name}_new")
    else:
        conn.execute(f"ALTER TABLE {name}_new RENAME TO {name}")
        for (idx,) in conn.execute("SELECT indexname FROM pg_indexes WHERE tablename = %s", (name,)).fetchall():
            if "_new" in idx:
                new = idx.replace("_new", "")
                conn.execute(f'ALTER INDEX "{idx}" RENAME TO "{new}"')
