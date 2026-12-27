"""Link selling stockholders (entities) and people to the rest of FURP by exact name (owner, 2026-12-11). Deterministic, no AI.

Entities: normalized holder name equals the normalized name of a record in xref_names (nonprofits, funds, SEC filers, committees ...); names matching more than MAX_DST records
are generic and skipped. Written both ways to xlinks (linker 'sellers'); key = sellers.holders.name_norm, kind 'sec_seller'.
Also keeps the two summary views the hub reads (sellers.frequent, sellers.biggest_issuers), refreshed in place.
Only differences are written: link(keys) recomputes the given names, adds missing links and drops ones that no longer match.
loader.sellers update calls update() with the night's new filings.
    python -m loader.sellers_link run          every name (still writes only the differences)
"""
from __future__ import annotations

from loader import db
from loader.recalls import core

MAX_DST = 5
NORM_SQL = "regexp_replace(regexp_replace(upper(replace({c}, '&', ' AND ')), '[^A-Z0-9 ]+', ' ', 'g'), '\\s+', ' ', 'g')"


HOW = "EXACT name (selling stockholder in an SEC filing)"
# (name, definition, unique column, sort column, sort index name)
VIEWS = (("frequent", """SELECT name_norm, max(name_raw) AS name, count(DISTINCT cik) AS issuers, count(*) AS rows, max(filed) AS last, sum(shares_offered) AS shares
        FROM sellers.holders GROUP BY name_norm HAVING count(DISTINCT cik) >= 2""", "name_norm", "issuers", "frequent_issuers_idx"),
         ("biggest_issuers", """SELECT cik, max(issuer) AS issuer, count(DISTINCT name_norm) AS holders, max(filed) AS last FROM sellers.holders GROUP BY cik""",
          "cik", "holders", "biggest_issuers_holders_idx"))


def views(conn):
    """Refresh in place (readers are not blocked, nothing is dropped)."""
    for name, sql, uniq, sort, idx in VIEWS:
        if conn.execute("SELECT to_regclass(%s) IS NULL", (f"sellers.{name}",)).fetchone()[0]:
            conn.execute(f"CREATE MATERIALIZED VIEW sellers.{name} AS {sql}")
            conn.execute(f"CREATE INDEX {idx} ON sellers.{name} ({sort} DESC)")
        conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {name}_uq ON sellers.{name} ({uniq})")
        conn.commit()
        conn.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY sellers.{name}")
        conn.commit()


def link(conn, keys):
    """Recompute the links of these holder names only. keys: name_norm values (entity holders), or None for every one.
    Returns (rows added, rows removed)."""
    where, args = ("", ()) if keys is None else (" AND name_norm = ANY(%s)", (list(keys),))
    conn.execute("DROP TABLE IF EXISTS _h, _m")
    conn.execute(f"CREATE TEMP TABLE _h AS SELECT name_norm AS key, max(name_raw) AS name FROM sellers.holders WHERE kind = 'entity'{where} GROUP BY 1", args)
    if keys is None:
        conn.execute(f"""CREATE TEMP TABLE _m AS SELECT h.key, h.name, x.kind, x.key AS dkey, x.name AS dname, x.state AS dst
            FROM _h h JOIN xref_names x ON trim({NORM_SQL.format(c='x.name')}) = h.key WHERE x.kind <> 'sec_seller'""")
    else:       # through the (core, state) index, so a night's names never scan all of xref_names
        conn.execute("CREATE TEMP TABLE _c (key text, core text) ON COMMIT DROP")
        with conn.cursor() as cur:
            db.copy_rows(cur, "_c", ["key", "core"], ((r[0], core(r[1])[:200]) for r in conn.execute("SELECT key, name FROM _h").fetchall()))
        conn.execute("ANALYZE _c")
        conn.execute(f"""CREATE TEMP TABLE _m AS SELECT h.key, h.name, x.kind, x.key AS dkey, x.name AS dname, x.state AS dst
            FROM _c c JOIN _h h ON h.key = c.key JOIN xref_names x ON x.core = c.core AND trim({NORM_SQL.format(c='x.name')}) = h.key
            WHERE x.kind <> 'sec_seller'""")
    conn.execute(f"DELETE FROM _m WHERE key IN (SELECT key FROM _m GROUP BY key HAVING count(*) > {MAX_DST})")
    conn.execute("CREATE INDEX ON _m (key, kind, dkey)")
    conn.execute("ANALYZE _m")
    scope = "" if keys is None else " AND l.{k} = ANY(%s)"
    removed = 0
    for mine, other in (("src", "dst"), ("dst", "src")):
        removed += conn.execute(f"""DELETE FROM xlinks l WHERE l.linker = 'sellers' AND l.{mine}_kind = 'sec_seller'{scope.format(k=mine + '_key')}
            AND NOT EXISTS (SELECT 1 FROM _m m WHERE m.key = l.{mine}_key AND m.kind = l.{other}_kind AND m.dkey = l.{other}_key)""", args).rowcount
    added = conn.execute(f"""INSERT INTO xlinks (src_kind, src_key, src_name, src_state, dst_kind, dst_key, dst_name, how, linker, added)
        SELECT 'sec_seller', key, name, NULL, kind, dkey, dname, '{HOW}', 'sellers', now() FROM _m ON CONFLICT DO NOTHING""").rowcount
    added += conn.execute(f"""INSERT INTO xlinks (src_kind, src_key, src_name, src_state, dst_kind, dst_key, dst_name, how, linker, added)
        SELECT kind, dkey, dname, dst, 'sec_seller', key, name, '{HOW}', 'sellers', now() FROM _m ON CONFLICT DO NOTHING""").rowcount
    conn.commit()
    return added, removed


def update(conn, accessions):
    """After a load: link the names in the new filings, plus names of records other loaders added or changed since the last link.
    Returns (links added, links removed, the time linked up to)."""
    conn.execute("SET statement_timeout = '30min'")
    now = conn.execute("SELECT now()").fetchone()[0]
    since = conn.execute("""SELECT coalesce((SELECT max(linked_to) FROM sellers.checks),
                            (SELECT max(added) FROM xlinks WHERE linker = 'sellers'), now() - interval '7 days')""").fetchone()[0]
    keys = {r[0] for r in conn.execute("SELECT DISTINCT name_norm FROM sellers.holders WHERE accession = ANY(%s) AND kind = 'entity'", (list(accessions),))}
    keys |= {r[0] for r in conn.execute(f"""SELECT DISTINCT h.name_norm FROM xref_names x
        JOIN sellers.holders h ON h.name_norm = trim({NORM_SQL.format(c='x.name')})
        WHERE x.updated > %s AND x.kind <> 'sec_seller' AND h.kind = 'entity'""", (since,))}
    conn.commit()
    added = removed = 0
    if keys:
        added, removed = link(conn, keys)
    if accessions:
        views(conn)
    return added, removed, now


def run():
    conn = db.connect()
    conn.execute("SET statement_timeout = 0")
    conn.execute("CREATE INDEX IF NOT EXISTS holders_ts ON sellers.holders USING gin (to_tsvector('simple', name_norm))")
    added, removed = link(conn, None)
    views(conn)
    print(f"links: {added:,} rows added, {removed:,} removed")


if __name__ == "__main__":
    run()
