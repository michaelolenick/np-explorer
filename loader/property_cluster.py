"""Cluster LLC buyers into networks, deterministically (owner, 2026-12-10).

Edges (no AI, no fuzzy matching): two LLC names are linked when they share a normalized mailing address on deeds (property.transfers.grantee_addr)
or a registered-agent / principal address in the state registries (property.entities), provided that address is used by at most MAX_PER_KEY
distinct LLCs (larger ones are commercial registered agents and say nothing). Clusters are connected components. A parent is recorded only
where a public record ties it (property.parent_links: LLC or cluster -> parent, evidence URL). Everything fuzzy goes to property.candidates.

    python -m loader.property_cluster run | status
"""
from __future__ import annotations

import hashlib
import sys
from collections import defaultdict

from loader import db
from loader.property_common import DDL, ENTITY_DDL, addr_norm

MAX_PER_KEY = 150

EXTRA = """
CREATE TABLE IF NOT EXISTS property.parent_links (
    id bigserial PRIMARY KEY, llc_norm text, cluster_id text, parent text NOT NULL, parent_norm text NOT NULL, evidence_url text NOT NULL, evidence_note text,
    retrieved_at timestamptz NOT NULL DEFAULT now(), CHECK (llc_norm IS NOT NULL OR cluster_id IS NOT NULL));
CREATE TABLE IF NOT EXISTS property.llc_clusters (cluster_id text NOT NULL, member_norm text NOT NULL, via text, key text, PRIMARY KEY (cluster_id, member_norm));
CREATE INDEX IF NOT EXISTS property_cl_member ON property.llc_clusters (member_norm);
CREATE TABLE IF NOT EXISTS property.cluster_summary (cluster_id text PRIMARY KEY, label text, n_llcs integer, deals integer, parcels integer, price numeric, acres numeric,
    first_sale date, last_sale date, counties text[], parent text, parent_url text, computed timestamptz DEFAULT now());
CREATE MATERIALIZED VIEW IF NOT EXISTS property.deals AS
  SELECT source, county, state, deed_no, sale_date, grantee_norm, max(grantee) AS grantee, max(grantee_kind) AS grantee_kind, max(grantor) AS grantor, max(grantor_norm) AS grantor_norm,
         max(price) AS price, count(*) AS parcels, min(ptype) AS ptype, min(site_city) AS city, sum(acres) AS acres, min(source_url) AS source_url
  FROM property.transfers GROUP BY source, county, state, deed_no, sale_date, grantee_norm;
CREATE INDEX IF NOT EXISTS property_deals_grantee ON property.deals (grantee_norm);
CREATE INDEX IF NOT EXISTS property_deals_grantor ON property.deals (grantor_norm);
CREATE INDEX IF NOT EXISTS property_deals_county ON property.deals (county, sale_date);
"""


class DSU:
    def __init__(self): self.p = {}
    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x
    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


DEALS_KEY = "source, county, state, deed_no, sale_date, grantee_norm"


def refresh_deals(conn):
    """Refresh in place without blocking readers (needs one unique index, made once)."""
    conn.execute("SET lock_timeout = '10s'")
    conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS property_deals_uq ON property.deals ({DEALS_KEY})")
    conn.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY property.deals")
    conn.execute("SET lock_timeout = 0")


def run():
    conn = db.connect()
    conn.execute("SET lock_timeout = '10s'")
    for s in (DDL, ENTITY_DDL, EXTRA):
        conn.execute(s)
    conn.commit()
    refresh_deals(conn)
    conn.commit()
    keys = defaultdict(set)          # (via, addrkey) -> {llc_norm}
    for name, addr in conn.execute("SELECT DISTINCT grantee_norm, grantee_addr FROM property.transfers WHERE grantee_kind='llc' AND grantee_addr <> ''"):
        k = addr_norm(addr)
        if len(k) > 8:
            keys[("deed_mail_addr", k)].add(name)
    for name, pa, aa, ag in conn.execute("SELECT name_norm, principal_addr_norm, agent_addr_norm, agent_norm FROM property.entities WHERE kind='llc'"):
        if pa and len(pa) > 8: keys[("principal_addr", pa)].add(name)
        if aa and len(aa) > 8: keys[("agent_addr", aa)].add(name)
        if ag and len(ag) > 5: keys[("agent_name", ag)].add(name)
    conn.commit()           # nothing held open while the clusters are worked out
    dsu = DSU()
    link = {}
    for (via, k), names in keys.items():
        if 2 <= len(names) <= MAX_PER_KEY:
            ns = sorted(names)
            for n in ns[1:]:
                dsu.union(ns[0], n)
            for n in ns:
                link.setdefault(n, (via, k))
    comp = defaultdict(list)
    for n in link:
        comp[dsu.find(n)].append(n)
    rows = []
    for root, ms in comp.items():
        if len(ms) < 2:
            continue
        cid = hashlib.sha1(min(ms).encode()).hexdigest()[:12]
        rows += [(cid, m, link[m][0], link[m][1]) for m in ms]
    # in place: only rows that differ are written, readers never see an empty table
    db.write_differences(conn, "property.llc_clusters", ["cluster_id", "member_norm", "via", "key"], rows, least=0.5)
    cols = "cluster_id, label, n_llcs, deals, parcels, price, acres, first_sale, last_sale, counties, parent, parent_url"
    conn.execute(f"CREATE TEMP TABLE _cs AS SELECT {cols} FROM property.cluster_summary WITH NO DATA")
    conn.execute(f"""
        INSERT INTO _cs ({cols})
        SELECT c.cluster_id,
               (array_agg(c.key ORDER BY length(c.key), c.key))[1],
               count(DISTINCT c.member_norm), count(d.deed_no), coalesce(sum(d.parcels),0), sum(d.price), sum(d.acres),
               min(d.sale_date), max(d.sale_date), array_agg(DISTINCT d.county ORDER BY d.county) FILTER (WHERE d.county IS NOT NULL),
               (SELECT p.parent FROM property.parent_links p WHERE p.cluster_id = c.cluster_id OR p.llc_norm IN (SELECT member_norm FROM property.llc_clusters x WHERE x.cluster_id = c.cluster_id) LIMIT 1),
               (SELECT p.evidence_url FROM property.parent_links p WHERE p.cluster_id = c.cluster_id OR p.llc_norm IN (SELECT member_norm FROM property.llc_clusters x WHERE x.cluster_id = c.cluster_id) LIMIT 1)
        FROM property.llc_clusters c LEFT JOIN property.deals d ON d.grantee_norm = c.member_norm
        GROUP BY c.cluster_id""")
    rest = [c.strip() for c in cols.split(",")][1:]
    conn.execute("DELETE FROM property.cluster_summary t WHERE NOT EXISTS (SELECT 1 FROM _cs n WHERE n.cluster_id = t.cluster_id)")
    conn.execute(f"""INSERT INTO property.cluster_summary ({cols}) SELECT {cols} FROM _cs
        ON CONFLICT (cluster_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in rest)}, computed = now()
        WHERE ({', '.join('property.cluster_summary.' + c for c in rest)}) IS DISTINCT FROM ({', '.join('excluded.' + c for c in rest)})""")
    conn.execute("DROP TABLE _cs")
    conn.commit()
    print(f"{len(rows):,} LLC memberships in {len({r[0] for r in rows}):,} clusters; {sum(1 for k, v in keys.items() if len(v) > MAX_PER_KEY):,} keys skipped as commercial agents")


def status():
    c = db.connect()
    print(c.execute("SELECT count(*), sum(n_llcs), max(n_llcs) FROM property.cluster_summary").fetchone())
    for r in c.execute("SELECT cluster_id, label, n_llcs, deals, price, last_sale FROM property.cluster_summary WHERE price IS NOT NULL ORDER BY price DESC LIMIT 8"):
        print(r)


if __name__ == "__main__":
    status() if len(sys.argv) > 1 and sys.argv[1] == "status" else run()
