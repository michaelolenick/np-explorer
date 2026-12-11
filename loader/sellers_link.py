"""Link selling stockholders (entities) and people to the rest of FURP by exact name (owner, 2026-12-11). Deterministic, no AI.

Entities: normalized holder name equals the normalized name of a record in xref_names (nonprofits, funds, SEC filers, committees ...); names matching more than MAX_DST records
are generic and skipped. Written both ways to xlinks (linker 'sellers'); key = sellers.holders.name_norm, kind 'sec_seller'.
Also builds the two summary views the hub reads (sellers.frequent, sellers.biggest_issuers).
    python -m loader.sellers_link run
"""
from __future__ import annotations

from loader import db

MAX_DST = 5
NORM_SQL = "regexp_replace(regexp_replace(upper(replace({c}, '&', ' AND ')), '[^A-Z0-9 ]+', ' ', 'g'), '\\s+', ' ', 'g')"


def run():
    conn = db.connect()
    conn.execute("SET statement_timeout = 0")
    conn.execute("CREATE INDEX IF NOT EXISTS holders_ts ON sellers.holders USING gin (to_tsvector('simple', name_norm))")
    conn.execute("""CREATE TEMP TABLE _h AS SELECT name_norm AS key, max(name_raw) AS name FROM sellers.holders WHERE kind = 'entity' GROUP BY 1""")
    conn.execute(f"""CREATE TEMP TABLE _m AS SELECT h.key, h.name, x.kind, x.key AS dkey, x.name AS dname, x.state AS dst
        FROM _h h JOIN xref_names x ON trim({NORM_SQL.format(c='x.name')}) = h.key WHERE x.kind <> 'sec_seller'""")
    conn.execute(f"DELETE FROM _m WHERE key IN (SELECT key FROM _m GROUP BY key HAVING count(*) > {MAX_DST})")
    n = conn.execute("SELECT count(*) FROM _m").fetchone()[0]
    conn.execute("DELETE FROM xlinks WHERE linker = 'sellers'")
    conn.execute("""INSERT INTO xlinks (src_kind, src_key, src_name, src_state, dst_kind, dst_key, dst_name, how, linker, added)
        SELECT 'sec_seller', key, name, NULL, kind, dkey, dname, 'EXACT name (selling stockholder in an SEC filing)', 'sellers', now() FROM _m ON CONFLICT DO NOTHING""")
    conn.execute("""INSERT INTO xlinks (src_kind, src_key, src_name, src_state, dst_kind, dst_key, dst_name, how, linker, added)
        SELECT kind, dkey, dname, dst, 'sec_seller', key, name, 'EXACT name (selling stockholder in an SEC filing)', 'sellers', now() FROM _m ON CONFLICT DO NOTHING""")
    conn.execute("DROP MATERIALIZED VIEW IF EXISTS sellers.frequent")
    conn.execute("""CREATE MATERIALIZED VIEW sellers.frequent AS
        SELECT name_norm, max(name_raw) AS name, count(DISTINCT cik) AS issuers, count(*) AS rows, max(filed) AS last, sum(shares_offered) AS shares
        FROM sellers.holders GROUP BY name_norm HAVING count(DISTINCT cik) >= 2""")
    conn.execute("CREATE INDEX ON sellers.frequent (issuers DESC)")
    conn.execute("DROP MATERIALIZED VIEW IF EXISTS sellers.biggest_issuers")
    conn.execute("""CREATE MATERIALIZED VIEW sellers.biggest_issuers AS
        SELECT cik, max(issuer) AS issuer, count(DISTINCT name_norm) AS holders, max(filed) AS last FROM sellers.holders GROUP BY cik""")
    conn.execute("CREATE INDEX ON sellers.biggest_issuers (holders DESC)")
    conn.commit()
    print(f"{n:,} exact-name links, written both ways")


if __name__ == "__main__":
    run()
