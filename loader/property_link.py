"""Link property buyers/LLCs to the rest of FURP by exact name (owner, 2026-12-10).

Rule (deterministic, no AI): a buyer's normalized name equals the normalized name of a record in xref_names (nonprofits, committees, SEC filers,
contractors, lobbying clients, ...), and the states agree where both are known. Names matching more than MAX_DST records are generic and skipped.
Writes xlinks rows both ways (linker 'property'): src_kind/dst_kind 'property_llc' (key = normalized buyer name) <-> the other kind.

    python -m loader.property_link run
"""
from __future__ import annotations

from loader import db

MAX_DST = 5
NORM_SQL = "regexp_replace(regexp_replace(upper(replace({c}, '&', ' AND ')), '[^A-Z0-9 ]+', ' ', 'g'), '\\s+', ' ', 'g')"


def run():
    conn = db.connect()
    conn.execute("SET statement_timeout = 0")
    conn.execute("""CREATE TEMP TABLE _b AS
        SELECT grantee_norm AS key, max(grantee) AS name,
               (regexp_match(max(grantee_addr), ' ([A-Z]{2}) [0-9]{5}'))[1] AS st
        FROM property.transfers WHERE grantee_kind IN ('llc','corp','lp') GROUP BY 1""")
    conn.execute(f"""CREATE TEMP TABLE _m AS
        SELECT b.key, b.name, b.st, x.kind, x.key AS dkey, x.name AS dname, x.state AS dst
        FROM _b b JOIN xref_names x ON trim({NORM_SQL.format(c='x.name')}) = b.key
        WHERE x.kind NOT IN ('property_llc') AND (b.st IS NULL OR x.state IS NULL OR b.st = x.state)""")
    conn.execute(f"DELETE FROM _m WHERE key IN (SELECT key FROM _m GROUP BY key HAVING count(*) > {MAX_DST})")
    n = conn.execute("SELECT count(*) FROM _m").fetchone()[0]
    # only the differences: links that no longer match go, new ones come in
    conn.execute("CREATE INDEX ON _m (key, kind, dkey)")
    conn.execute("ANALYZE _m")
    for mine, other in (("src", "dst"), ("dst", "src")):
        conn.execute(f"""DELETE FROM xlinks l WHERE l.linker = 'property' AND l.{mine}_kind = 'property_llc'
            AND NOT EXISTS (SELECT 1 FROM _m m WHERE m.key = l.{mine}_key AND m.kind = l.{other}_kind AND m.dkey = l.{other}_key)""")
    conn.execute("""INSERT INTO xlinks (src_kind, src_key, src_name, src_state, dst_kind, dst_key, dst_name, how, linker, added)
        SELECT 'property_llc', key, name, st, kind, dkey, dname, 'EXACT name (property records buyer or LLC)', 'property', now() FROM _m ON CONFLICT DO NOTHING""")
    conn.execute("""INSERT INTO xlinks (src_kind, src_key, src_name, src_state, dst_kind, dst_key, dst_name, how, linker, added)
        SELECT kind, dkey, dname, dst, 'property_llc', key, name, 'EXACT name (property records buyer or LLC)', 'property', now() FROM _m ON CONFLICT DO NOTHING""")
    conn.commit()
    print(f"{n:,} exact-name links, written both ways")


if __name__ == "__main__":
    run()
