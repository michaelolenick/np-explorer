"""Build or refresh the leaderboard materialized views (definitions in app/boards.py).

A board whose SQL is unchanged is refreshed in place (REFRESH ... CONCURRENTLY, so
pages keep working). A board whose SQL changed, or that doesn't exist yet, is
built beside the live one and swapped in. board_entries (who appears on which
board, for search) is rebuilt and swapped the same way. Run by load.py boards
and after every data load.
"""

from __future__ import annotations

import os
from pathlib import Path
import contextlib
import datetime as dt
import hashlib

from app import boards as B
from loader import db, turn

# One build at a time: refresh_board builds into <view>__new and refresh_entries into board_entries__new, names
# shared by every caller (nightly, health repair, one-off scripts). Session-level advisory lock, re-entrant.
BUILD_LOCK = 778103

INDEXES = ["(pos)", "(tax_year)", "(form_type)", "(state)", "(subject_kind, subject_key)", "(ein)"]


def _exists(conn, name: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def _definition(board) -> str:
    return hashlib.sha1(board.sql.encode()).hexdigest()


def _prepare(conn) -> None:
    conn.execute("SET work_mem = '512MB'")
    conn.execute("SET statement_timeout = 0")
    conn.execute(f"SET pg_trgm.similarity_threshold = {B.LOOKALIKE_SIMILARITY}")


@contextlib.contextmanager
def build_lock(conn):
    """Hold the board-build advisory lock, after waiting in the load queue for another build to finish (loader/turn.py)."""
    if getattr(conn, "building_boards", 0):             # this run already has it
        yield
        return
    let_go = []
    turn.wait("boards", "leaderboards", lambda: conn if conn.execute("SELECT pg_try_advisory_lock(%s)", (BUILD_LOCK,)).fetchone()[0] else None,
              lambda c: not let_go and not c.closed)
    conn.building_boards = 1
    try:
        yield
    finally:
        conn.building_boards = 0
        let_go.append(1)
        with contextlib.suppress(Exception):
            conn.rollback()
            conn.execute("SELECT pg_advisory_unlock(%s)", (BUILD_LOCK,))
            conn.commit()


# --- Retiring base tables without taking boards down (2026-12-18) ---------------------------------------------
# On 2026-12-18 the nightly re-cluster ran DROP TABLE person_clusters_old ... CASCADE, which silently dropped every
# leaderboard materialized view built on those tables; the rebuild waits for the 19:00 Central quiet hours, so seven
# boards were gone for about 15 hours. Rule: no job drops a table a board depends on. A job that swaps a base table
# calls retire_table(): the old table is renamed and registered in board_pending_drops, and the old boards keep
# serving from it. The next boards refresh rebuilds those boards on the new table (forced, because their SQL is
# unchanged), and only then drops the old table, WITHOUT CASCADE. Anything still depending keeps the table.

DEFERRED = Path.home() / "furp-config" / "deferred_boards.txt"      # slugs waiting for the quiet hours


class BoardDependents(RuntimeError):
    pass


def ensure_pending(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS board_pending_drops (
                        table_name text PRIMARY KEY, live_name text, registered timestamptz NOT NULL DEFAULT now())""")


def dependents(conn, tables: list[str]) -> list[str]:
    """Views and materialized views (schema.name) whose query reads any of the given tables."""
    rows = conn.execute("""
        SELECT DISTINCT vn.nspname || '.' || v.relname
        FROM pg_depend d
        JOIN pg_rewrite r ON r.oid = d.objid AND d.classid = 'pg_rewrite'::regclass
        JOIN pg_class v ON v.oid = r.ev_class
        JOIN pg_namespace vn ON vn.oid = v.relnamespace
        WHERE d.refclassid = 'pg_class'::regclass AND d.refobjid = ANY(%s::regclass[]) AND v.oid <> d.refobjid
        ORDER BY 1""", (list(tables),)).fetchall()
    return [r[0] for r in rows]


def assert_no_board_dependents(conn, tables: list[str]) -> None:
    """Raise before a DROP that would take a view with it (never use CASCADE instead)."""
    deps = dependents(conn, tables)
    if deps:
        raise BoardDependents(f"refusing to drop {', '.join(tables)}: views depend on it: {', '.join(deps)}")


def _qualified(conn, name: str) -> str:
    row = conn.execute("SELECT n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                       "WHERE c.oid = to_regclass(%s)", (name,)).fetchone()
    if not row:
        raise ValueError(f"no such table: {name}")
    return row[0]


def retire_table(conn, live: str, stamp: str | None = None) -> str:
    """Rename `live` to <name>_old_<stamp> and register it for a later safe drop. Run in the swap's own transaction
    (the caller commits), before renaming the new table into place. Returns the old table's qualified name."""
    ensure_pending(conn)
    q = _qualified(conn, live)
    schema, name = q.split(".", 1)
    old = f"{name}_old_{stamp or dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d%H%M%S')}"
    conn.execute(f"ALTER TABLE {q} RENAME TO {old}")
    conn.execute("INSERT INTO board_pending_drops (table_name, live_name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                 (f"{schema}.{old}", q))
    return f"{schema}.{old}"


def pending_tables(conn) -> list[str]:
    ensure_pending(conn)
    conn.commit()
    return [r[0] for r in conn.execute("SELECT table_name FROM board_pending_drops ORDER BY registered").fetchall()
            if conn.execute("SELECT to_regclass(%s) IS NOT NULL", (r[0],)).fetchone()[0]]


def stale_boards(conn) -> set[str]:
    """Slugs of boards whose view still reads a retired table (needs a forced rebuild on the new one)."""
    pend = pending_tables(conn)
    if not pend:
        return set()
    deps = set(dependents(conn, pend))
    return {b.slug for b in B.BOARDS if ("public." + b.view) in deps or b.view in deps}


def drop_retired(conn, status=None) -> list[str]:
    """Drop each retired table once nothing depends on it (plain DROP, never CASCADE). Returns tables kept."""
    say = (status.emit if hasattr(status, "emit") else print) if status else print
    kept = []
    for t in pending_tables(conn):
        deps = dependents(conn, [t])
        if deps:
            kept.append(t)
            say(f"boards: kept {t}: still read by {', '.join(deps)}")
            continue
        try:
            conn.execute("SET lock_timeout = '30s'")
            conn.execute(f"DROP TABLE {t}")
            conn.execute("DELETE FROM board_pending_drops WHERE table_name = %s", (t,))
            conn.commit()
            say(f"boards: dropped retired table {t}")
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            kept.append(t)
            say(f"boards: could not drop {t} ({type(e).__name__}); kept")
        finally:
            conn.execute("SET lock_timeout = 0")
            conn.commit()
    return kept


def board_problems(conn) -> dict:
    """What the board watcher and health.py report: boards that were built with rows but whose view is now missing
    or empty, an empty board_entries, retired tables kept over 40 hours. A board with no board_meta row (never
    built) or built with zero rows (dataset not loaded yet) is not a problem."""
    meta = {slug: n for slug, n in conn.execute("SELECT slug, n_rows FROM board_meta").fetchall()}
    missing, empty = [], []
    for b in B.BOARDS:
        if (meta.get(b.slug) or 0) <= 0:
            continue
        if not _exists(conn, b.view):
            missing.append(b.slug)
        elif not conn.execute(f"SELECT EXISTS (SELECT 1 FROM {b.view} LIMIT 1)").fetchone()[0]:
            empty.append(b.slug)
    entries_empty = bool(meta) and not (_exists(conn, "board_entries") and
                                        conn.execute("SELECT EXISTS (SELECT 1 FROM board_entries LIMIT 1)").fetchone()[0])
    ensure_pending(conn)
    conn.commit()
    old = [r[0] for r in conn.execute("SELECT table_name FROM board_pending_drops WHERE registered < now() - interval '40 hours'").fetchall()
           if _exists(conn, r[0])]
    return {"missing": missing, "empty": empty, "entries_empty": entries_empty, "retired_kept": old}


def refresh_board(conn, board, status=None, force: bool = False) -> int:
    with build_lock(conn):
        return _refresh_board(conn, board, status, force)


def _refresh_board(conn, board, status=None, force: bool = False) -> int:
    if status:
        status.phase = f"boards: {board.slug}"
    view, new = board.view, board.view + "__new"
    known = conn.execute("SELECT definition FROM board_meta WHERE slug = %s", (board.slug,)).fetchone()
    if _exists(conn, view) and known and known[0] == _definition(board) and not force:
        conn.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {view}")
    else:
        conn.execute(f"DROP MATERIALIZED VIEW IF EXISTS {new}")
        conn.execute(f"CREATE MATERIALIZED VIEW {new} AS {board.sql}")
        conn.execute(f"CREATE UNIQUE INDEX ON {new} (pos)")
        for cols in INDEXES[1:] + (["(org_pos)"] if board.per_org else []):
            conn.execute(f"CREATE INDEX ON {new} {cols}")
        conn.commit()
        conn.execute("SET lock_timeout = '30s'")
        conn.execute(f"DROP MATERIALIZED VIEW IF EXISTS {view}")
        conn.execute(f"ALTER MATERIALIZED VIEW {new} RENAME TO {view}")
        # Index names follow the view name, so later rebuilds don't collide.
        for (idx,) in conn.execute("SELECT indexname FROM pg_indexes WHERE tablename = %s", (view,)).fetchall():
            if "__new" in idx:
                conn.execute(f'ALTER INDEX "{idx}" RENAME TO "{idx.replace("__new", "")}"')
        conn.execute("SET lock_timeout = 0")
    n, y0, y1 = conn.execute(f"SELECT count(*), min(tax_year), max(tax_year) FROM {view}").fetchone()
    conn.execute("""INSERT INTO board_meta (slug, definition, refreshed_at, n_rows, year_min, year_max)
                    VALUES (%s, %s, now(), %s, %s, %s)
                    ON CONFLICT (slug) DO UPDATE SET definition = excluded.definition,
                        refreshed_at = excluded.refreshed_at, n_rows = excluded.n_rows,
                        year_min = excluded.year_min, year_max = excluded.year_max""",
                 (board.slug, _definition(board), n, y0, y1))
    conn.commit()
    if status:
        status.emit(f"boards: {board.slug} {n:,} rows, tax years {y0}-{y1}")
    return n


def entries_sql(views: list[tuple[str, str]]) -> str:
    """Best rank per subject per board, plus the lookalike twins."""
    parts = []
    for slug, view in views:
        parts.append(f"""SELECT '{slug}'::text AS slug, subject_kind, subject_key, subject_name, subject_norm,
                                subject_url, rank FROM {view}""")
        if slug == "lookalikes":
            parts.append(f"""SELECT '{slug}', 'org', twin_ein, twin_name, {B.norm_sql('twin_name')},
                                    '/org/' || twin_ein, rank FROM {view}""")
    return f"""
        SELECT e.slug, e.subject_kind, e.subject_key, max(e.subject_name) AS subject_name,
               max(e.subject_norm) AS subject_norm, max(e.subject_url) AS subject_url,
               min(e.rank) AS best_rank, max(m.n_rows) AS n_rows
        FROM ({" UNION ALL ".join(parts)}) e
        JOIN board_meta m ON m.slug = e.slug
        GROUP BY e.slug, e.subject_kind, e.subject_key"""


def refresh_entries(conn, status=None, slugs: list[str] | None = None) -> int:
    """The search index of who is on which board. slugs: only these boards changed, so only their rows that differ are written: rebuilding all
    15 million rows after every small rebuild held the lock six minutes each time (2026-12-27)."""
    with build_lock(conn):
        if slugs is not None and conn.execute("SELECT to_regclass('board_entries_slug_idx') IS NOT NULL").fetchone()[0]:
            return _merge_entries(conn, slugs, status)
        return _refresh_entries(conn, status)


def _merge_entries(conn, slugs: list[str], status=None) -> int:
    if status:
        status.phase = "boards: search index"
    views = [(b.slug, b.view) for b in B.BOARDS if b.slug in slugs and _exists(conn, b.view)]
    if not views:
        return 0
    cols = "slug, subject_kind, subject_key, subject_name, subject_norm, subject_url, best_rank, n_rows"
    conn.execute("DROP TABLE IF EXISTS be_now")
    conn.execute("CREATE TEMP TABLE be_now AS " + entries_sql(views))
    conn.execute("CREATE INDEX ON be_now (slug, subject_kind, subject_key)")
    conn.execute("ANALYZE be_now")
    same = " AND ".join(f"n.{c} IS NOT DISTINCT FROM b.{c}" if c not in ("slug", "subject_kind", "subject_key") else f"n.{c} = b.{c}" for c in cols.split(", "))
    gone = conn.execute(f"DELETE FROM board_entries b WHERE b.slug = ANY(%s) AND NOT EXISTS (SELECT 1 FROM be_now n WHERE {same})",
                        ([s for s, _ in views],)).rowcount
    put = conn.execute(f"""INSERT INTO board_entries ({cols}) SELECT {cols} FROM be_now n
                           WHERE NOT EXISTS (SELECT 1 FROM board_entries b WHERE b.slug = n.slug AND b.subject_kind = n.subject_kind
                                             AND b.subject_key = n.subject_key)""").rowcount
    conn.execute("DROP TABLE be_now")
    conn.commit()
    if status:
        status.emit(f"boards: search index: {put:,} entries written, {gone:,} removed ({len(views)} boards)")
    return put


def _refresh_entries(conn, status=None) -> int:
    if status:
        status.phase = "boards: search index"
    views = [(b.slug, b.view) for b in B.BOARDS if _exists(conn, b.view)]
    conn.execute("DROP TABLE IF EXISTS board_entries__new")
    conn.execute("CREATE TABLE board_entries__new AS " + entries_sql(views))
    conn.execute("CREATE INDEX ON board_entries__new (subject_kind, subject_key)")
    conn.execute("CREATE INDEX ON board_entries__new (subject_norm text_pattern_ops)")
    conn.execute("CREATE INDEX ON board_entries__new (slug)")
    if db.has_extension(conn, "pg_trgm"):
        conn.execute("CREATE INDEX ON board_entries__new USING gin (subject_norm gin_trgm_ops)")
    conn.execute("ANALYZE board_entries__new")
    conn.commit()
    conn.execute("SET lock_timeout = '30s'")
    conn.execute("DROP TABLE IF EXISTS board_entries")
    conn.execute("ALTER TABLE board_entries__new RENAME TO board_entries")
    for (idx,) in conn.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'board_entries'").fetchall():
        if "__new" in idx:
            conn.execute(f'ALTER INDEX "{idx}" RENAME TO "{idx.replace("__new", "")}"')
    conn.commit()
    n = conn.execute("SELECT count(*) FROM board_entries").fetchone()[0]
    if status:
        status.emit(f"boards: search index {n:,} entries")
    return n


def refresh(status, only: list[str] | None = None) -> None:
    from loader import offpeak
    if os.environ.get("NP_DEFER") == "1" and os.environ.get("NP_NOW") != "1" and not offpeak.is_quiet():
        DEFERRED.parent.mkdir(exist_ok=True)
        with DEFERRED.open("a") as f:
            f.write("".join(s + "\n" for s in (only or ["ALL"])))
        print(f"boards: {len(only) if only else 'all'} queued for the quiet hours (scripts/deferred_boards.py)")
        return
    offpeak.wait("boards", status.emit if hasattr(status, "emit") else print)   # the DROP/RENAME blocks page queries
    status.phase = "boards"
    with db.connect() as conn:
        _prepare(conn)
        stale = stale_boards(conn)      # still reading a retired base table: rebuilt even if not asked for
        done = [b for b in B.BOARDS if not only or b.slug in only or b.slug in stale]
        for board in done:
            refresh_board(conn, board, status, force=board.slug in stale)
        refresh_entries(conn, status, [b.slug for b in done] if only else None)
        drop_retired(conn, status)
