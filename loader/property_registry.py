"""State business-registry open data -> property.entities / property.entity_roles (owner, 2026-12-10).

Free Socrata portals, through loader.fetch (one request at a time, paced, shared User-Agent; pages kept in /bulk/property/registry/<state> and the raw archive), resumable by offset, idempotent upserts:
  CO  https://data.colorado.gov/Business/Business-Entities-in-Colorado/4ykn-tg5h  (public domain; registered agent, addresses)
  OR  https://data.oregon.gov  tckn-sxa6 Active Businesses - ALL (registered agent / authorized rep rows; license not stated)
  NY  https://data.ny.gov      n9v6-gdp6 Active Corporations (DOS process, registered agent, chairman; license not stated)
No state here lists LLC members or managers; clustering rests on agent, address and filing date (deterministic only).
Iowa moved off Socrata (ez5t-3qay no longer resolves, 2026-12-10): not loaded, flagged for the owner.

    python -m loader.property_registry run --state CO|OR|NY [--max-pages N]
    python -m loader.property_registry update    NIGHTLY, all property sources (exit 9: nothing new)
    python -m loader.property_registry status

update: Colorado sends only rows with a newer :updated_at (daily). Oregon (weekly) and New York (monthly) republish every row, so they
are read only when the portal's rowsUpdatedAt moves. Maricopa (monthly file) is fetched when its item changed, Prince William weekly.
Only rows that differ are written; nothing is removed for entities or parcels that left a source. State is in property.checks.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import sys
import tarfile
from datetime import date
from pathlib import Path

from loader import db
from loader import fetch as polite   # this module has its own fetch(client, host, rid, offset), so the helper is imported under another name
from loader.property_common import DDL, ENTITY_DDL, addr_norm, kind_of, norm

RAW = Path("/bulk/property/registry")
PAGE = 50000
SRC = {"CO": ("data.colorado.gov", "4ykn-tg5h"), "OR": ("data.oregon.gov", "tckn-sxa6"), "NY": ("data.ny.gov", "n9v6-gdp6")}
ECOLS = ["state", "entity_id", "name", "name_norm", "kind", "etype", "status", "formed", "principal_addr", "principal_addr_norm", "agent", "agent_norm",
         "agent_addr", "agent_addr_norm", "source", "source_url"]
RCOLS = ["state", "entity_id", "role", "person", "person_norm", "addr", "addr_norm", "source_url"]


def d(s):
    try:
        return date.fromisoformat((s or "")[:10]) or None
    except ValueError:
        return None


def j(*p):
    return " ".join(str(x).strip() for x in p if x and str(x).strip())


def map_co(r, url):
    agent = j(r.get("agentfirstname"), r.get("agentmiddlename"), r.get("agentlastname"), r.get("agentsuffix")) or (r.get("agentorganizationname") or "")
    aaddr = j(r.get("agentprincipaladdress1"), r.get("agentprincipaladdress2"), r.get("agentprincipalcity"), r.get("agentprincipalstate"), r.get("agentprincipalzipcode"))
    paddr = j(r.get("principaladdress1"), r.get("principaladdress2"), r.get("principalcity"), r.get("principalstate"), r.get("principalzipcode"))
    n = r.get("entityname") or ""
    return [(("CO", r["entityid"], n, norm(n), kind_of(n), r.get("entitytype"), r.get("entitystatus"), d(r.get("entityformdate")), paddr, addr_norm(paddr),
              agent, norm(agent), aaddr, addr_norm(aaddr), "co_entities", url))], []


def map_or(r, url):
    n = r.get("business_name") or ""
    who = j(r.get("first_name"), r.get("middle_name"), r.get("last_name"), r.get("suffix")) or (r.get("entity_of_record_name") or "")
    addr = j(r.get("address"), r.get("address_continued"), r.get("city"), r.get("state"), r.get("zip"))
    role = (r.get("associated_name_type") or "").upper()
    ent = ("OR", r["registry_number"], n, norm(n), kind_of(n), r.get("entity_type"), "ACTIVE", d(r.get("registry_date")), "", "", "", "", "", "", "or_active", url)
    roles = [("OR", r["registry_number"], role or "ASSOCIATED", who, norm(who), addr, addr_norm(addr), url)] if who else []
    if "AGENT" in role:
        ent = ent[:10] + (who, norm(who), addr, addr_norm(addr)) + ent[14:]
    elif "PRINCIPAL" in role or "MAILING" in role:
        ent = ent[:8] + (addr, addr_norm(addr)) + ent[10:]
    return [ent], roles


def map_ny(r, url):
    n = r.get("current_entity_name") or ""
    ag = r.get("registered_agent_name") or ""
    aaddr = j(r.get("registered_agent_address_1"), r.get("registered_agent_address_2"), r.get("registered_agent_city"), r.get("registered_agent_state"), r.get("registered_agent_zip"))
    paddr = j(r.get("dos_process_address_1"), r.get("dos_process_address_2"), r.get("dos_process_city"), r.get("dos_process_state"), r.get("dos_process_zip"))
    roles = []
    if r.get("dos_process_name"):
        roles.append(("NY", r["dos_id"], "DOS PROCESS", r["dos_process_name"], norm(r["dos_process_name"]), paddr, addr_norm(paddr), url))
    if r.get("chairman_name"):
        ca = j(r.get("chairman_address_1"), r.get("chairman_address_2"), r.get("chairman_city"), r.get("chairman_state"), r.get("chairman_zip"))
        roles.append(("NY", r["dos_id"], "CHAIRMAN", r["chairman_name"], norm(r["chairman_name"]), ca, addr_norm(ca), url))
    return [("NY", r["dos_id"], n, norm(n), kind_of(n), r.get("entity_type"), "ACTIVE", d(r.get("initial_dos_filing_date")), paddr, addr_norm(paddr),
             ag, norm(ag), aaddr, addr_norm(aaddr), "ny_active", url)], roles


MAPS = {"CO": map_co, "OR": map_or, "NY": map_ny}


def fetch(client, host, rid, offset, state=None):
    """One page of a Socrata dataset (client is unused, kept for the old signature). Live: the portal's SODA API through loader.fetch,
    the page kept in RAW/<state>; with --from-archive: the same page read back from the restored bundle."""
    f = RAW / (state or rid) / f"{offset:010d}.json"
    if polite.FROM_ARCHIVE:
        return json.loads(f.read_bytes()) if f.exists() else []
    try:
        r = polite.get(f"https://{host}/resource/{rid}.json", params={"$limit": PAGE, "$offset": offset, "$order": ":id"}, timeout=180, crawl=False)
        r.raise_for_status()
        rows = r.json()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"fetch failed: {e}")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(json.dumps(rows).encode())
    return rows


def _restore_pages(state):
    from loader import rawarchive
    d, tar = RAW / state, RAW / f"{state}.tar"
    rawarchive.restore("property_registry", tar, name=f"{state}.tar", date=polite.FROM_ARCHIVE)
    d.mkdir(parents=True, exist_ok=True)
    for x in d.glob("*"):
        x.unlink()
    with tarfile.open(tar) as tf:
        tf.extractall(d, filter="data")
    tar.unlink()


def merge(ents):
    """One row per entity; Oregon sends one row per associated name, so keep every non-blank field."""
    out = {}
    for e in ents:
        k = (e[0], e[1])
        if k not in out:
            out[k] = list(e)
        else:
            cur = out[k]
            for i, v in enumerate(e):
                if (cur[i] in (None, "")) and v not in (None, ""):
                    cur[i] = v
    return [tuple(v) for v in out.values()]


def load(cur, ents, roles):
    cur.execute("CREATE TEMP TABLE _e (LIKE property.entities INCLUDING DEFAULTS) ON COMMIT DROP")
    db.copy_rows(cur, "_e", ECOLS, merge(ents))
    ec = ", ".join(ECOLS)
    sets = ", ".join(f"{c}=CASE WHEN EXCLUDED.{c} IS NULL OR EXCLUDED.{c}::text = '' THEN property.entities.{c} ELSE EXCLUDED.{c} END" for c in ECOLS[2:]) + ", retrieved_at=now()"
    cur.execute(f"INSERT INTO property.entities ({ec}) SELECT {ec} FROM _e ON CONFLICT (state, entity_id) DO UPDATE SET {sets}")
    if roles:
        db.copy_rows(cur, "property.entity_roles", RCOLS, roles)


def run(state, max_pages):
    host, rid = SRC[state]
    conn = db.connect()
    conn.execute(DDL)
    conn.execute(ENTITY_DDL)
    conn.execute("CREATE TABLE IF NOT EXISTS property.registry_progress (state text PRIMARY KEY, next_offset bigint NOT NULL DEFAULT 0, done boolean NOT NULL DEFAULT false, updated timestamptz DEFAULT now())")
    conn.execute("INSERT INTO property.registry_progress (state) VALUES (%s) ON CONFLICT DO NOTHING", (state,))
    conn.commit()
    off = conn.execute("SELECT next_offset FROM property.registry_progress WHERE state=%s", (state,)).fetchone()[0]
    if polite.FROM_ARCHIVE:
        _restore_pages(state)
        off = 0
    url = f"https://{host}/resource/{rid}"
    pages = 0
    client = None
    while True:
        rows = fetch(client, host, rid, off, state)
        if not rows:
            conn.execute("UPDATE property.registry_progress SET done=true, updated=now() WHERE state=%s", (state,))
            conn.commit()
            polite.archive_dir("property_registry", RAW / state, name=f"{state}.tar")
            print(state, "done at", off)
            return
        ents, roles = [], []
        for r in rows:
            if not (r.get("entityid") or r.get("registry_number") or r.get("dos_id")):
                continue
            e, ro = MAPS[state](r, url)
            ents += e
            roles += ro
        with conn.cursor() as cur:
            if state == "OR":      # OR has one row per associated name: roles first, entities merged by the upsert below
                cur.execute("DELETE FROM property.entity_roles WHERE state='OR' AND entity_id = ANY(%s)", ([e[1] for e in ents],))
            load(cur, ents, roles)
        off += len(rows)
        conn.execute("UPDATE property.registry_progress SET next_offset=%s, updated=now() WHERE state=%s", (off, state))
        conn.commit()
        pages += 1
        print(state, off, flush=True)
        if max_pages and pages >= max_pages:
            return


# ---------- nightly update ----------
CHECKS = """CREATE TABLE IF NOT EXISTS property.checks (id bigserial PRIMARY KEY, source text NOT NULL, checked_at timestamptz NOT NULL DEFAULT now(),
    ok boolean NOT NULL, changed int NOT NULL DEFAULT 0, version text, note text)"""
BATCH = 25000
CO_START = "2026-12-09T00:00:00"      # the day before the first full load


def version_of(conn, source: str) -> str | None:
    """The source version last loaded (a successful check with a version)."""
    r = conn.execute("SELECT version FROM property.checks WHERE source = %s AND ok AND version IS NOT NULL ORDER BY id DESC LIMIT 1", (source,)).fetchone()
    return r[0] if r else None


def last_check(conn, source: str):
    return conn.execute("SELECT max(checked_at) FROM property.checks WHERE source = %s AND ok", (source,)).fetchone()[0]


def mark(conn, source: str, changed: int, version: str | None, note: str | None = None) -> None:
    conn.execute("INSERT INTO property.checks (source, ok, changed, version, note) VALUES (%s, true, %s, %s, %s)", (source, changed, version, note))
    conn.commit()


def pages(state: str, where: str | None):
    """Rows of a portal dataset, PAGE at a time (the raw pages are archived, gzipped)."""
    host, rid = SRC[state]
    off = 0
    while True:
        params = {"$limit": PAGE, "$offset": off, "$order": ":id", "$select": ":*,*"}
        if where:
            params["$where"] = where
        r = polite.get(f"https://{host}/resource/{rid}.json", params=params, timeout=300, crawl=False)
        r.raise_for_status()
        rows = r.json()
        if not rows:
            return
        polite.archive_bytes("property_registry", f"{state}-{off:010d}.json.gz", gzip.compress(r.content, 3))
        yield rows
        off += len(rows)
        if len(rows) < PAGE:
            return


def rows_updated_at(state: str) -> int:
    host, rid = SRC[state]
    r = polite.get(f"https://{host}/api/views/{rid}.json", timeout=120, crawl=False)
    r.raise_for_status()
    return int(r.json()["rowsUpdatedAt"])


def apply(conn, state: str) -> tuple[int, int]:
    """Write what differs between the staged _e/_r and the live tables, BATCH entities per transaction. Returns (entities, roles) written."""
    cols = ", ".join(ECOLS)
    conn.execute(f"CREATE TEMP TABLE _k AS SELECT DISTINCT ON (state, entity_id) {cols}, 0 AS b FROM _e ORDER BY state, entity_id")
    conn.execute(f"UPDATE _k SET b = x.b FROM (SELECT entity_id, (row_number() OVER (ORDER BY entity_id) - 1) / {BATCH} AS b FROM _k) x WHERE x.entity_id = _k.entity_id")
    conn.execute("CREATE INDEX ON _k (b)")
    conn.execute("CREATE INDEX ON _r (entity_id)")
    conn.execute("ANALYZE _k")
    conn.execute("ANALYZE _r")
    conn.commit()
    # a blank from the source never erases what we hold (same rule as the first load)
    eff = {c: f"CASE WHEN n.{c} IS NULL OR n.{c}::text = '' THEN t.{c} ELSE n.{c} END" for c in ECOLS[2:]}
    rc = "role, person, person_norm, addr, addr_norm, source_url"
    same = " AND ".join(f"n.{c} IS NOT DISTINCT FROM t.{c}" for c in rc.split(", "))
    ne = nr = 0
    for (b,) in conn.execute("SELECT DISTINCT b FROM _k ORDER BY 1").fetchall():
        ne += conn.execute(f"""UPDATE property.entities t SET {', '.join(f'{c} = {e}' for c, e in eff.items())}, retrieved_at = now() FROM _k n
            WHERE n.b = %s AND t.state = n.state AND t.entity_id = n.entity_id
              AND ({', '.join('t.' + c for c in eff)}) IS DISTINCT FROM ({', '.join(eff.values())})""", (b,)).rowcount
        ne += conn.execute(f"""INSERT INTO property.entities ({cols}) SELECT {', '.join('n.' + c for c in ECOLS)} FROM _k n WHERE n.b = %s
            AND NOT EXISTS (SELECT 1 FROM property.entities t WHERE t.state = n.state AND t.entity_id = n.entity_id)""", (b,)).rowcount
        if state != "CO":       # Colorado has no role rows
            nr += conn.execute(f"""DELETE FROM property.entity_roles t USING _k k WHERE k.b = %s AND t.state = %s AND t.entity_id = k.entity_id
                AND NOT EXISTS (SELECT 1 FROM _r n WHERE n.entity_id = t.entity_id AND {same})""", (b, state)).rowcount
            nr += conn.execute(f"""INSERT INTO property.entity_roles (state, entity_id, {rc})
                SELECT DISTINCT n.state, n.entity_id, {', '.join('n.' + c for c in rc.split(', '))} FROM _r n JOIN _k k ON k.entity_id = n.entity_id AND k.b = %s
                WHERE NOT EXISTS (SELECT 1 FROM property.entity_roles t WHERE t.state = n.state AND t.entity_id = n.entity_id AND {same})""", (b,)).rowcount
        conn.commit()
    conn.execute("DROP TABLE _k")
    conn.commit()
    return ne, nr


def update_state(conn, state: str) -> int:
    host, rid = SRC[state]
    url = f"https://{host}/resource/{rid}"
    stamp = rows_updated_at(state)
    held = version_of(conn, state)
    where, high = None, None
    if state == "CO":
        since = held or CO_START
        where, high = f":updated_at > '{since}'", since
    else:
        if held and stamp < int(held):
            raise RuntimeError(f"{state}: the portal's data is older than what is loaded")
        if held and stamp == int(held):
            mark(conn, state, 0, held)
            return 0
    conn.execute("DROP TABLE IF EXISTS _e, _r")
    conn.execute("CREATE TEMP TABLE _e (LIKE property.entities INCLUDING DEFAULTS)")
    conn.execute("CREATE TEMP TABLE _r (LIKE property.entity_roles INCLUDING DEFAULTS)")
    n, merged = 0, []
    for rows in pages(state, where):
        ents, roles = [], []
        for r in rows:
            if state == "CO":
                high = max(high, r.get(":updated_at", "")[:19])
            if not (r.get("entityid") or r.get("registry_number") or r.get("dos_id")):
                continue
            e, ro = MAPS[state](r, url)
            ents += e
            roles += ro
        n += len(rows)
        with conn.cursor() as cur:
            if state == "OR":       # one row per associated name: merge over the whole file
                merged = merge(merged + ents)
            else:
                db.copy_rows(cur, "_e", ECOLS, ents)
            db.copy_rows(cur, "_r", RCOLS, roles)
        conn.commit()
        print(f"  {state}: {n:,} rows read", flush=True)
    if merged:
        with conn.cursor() as cur:
            db.copy_rows(cur, "_e", ECOLS, merged)
    if state != "CO":
        if rows_updated_at(state) != stamp:
            raise RuntimeError(f"{state}: the dataset changed while it was being read; next run")
        have = conn.execute("SELECT count(*) FROM property.entities WHERE state = %s", (state,)).fetchone()[0]
        got = conn.execute("SELECT count(DISTINCT entity_id) FROM _e").fetchone()[0]
        if got < 0.8 * have:
            raise RuntimeError(f"{state}: only {got:,} entities read, {have:,} held; nothing changed")
    ne, nr = apply(conn, state)
    conn.execute("DROP TABLE _e, _r")
    mark(conn, state, ne + nr, high if state == "CO" else str(stamp), f"{n} rows read, {ne} entity and {nr} role rows written")
    print(f"{state}: {n:,} rows read, {ne:,} entities and {nr:,} role rows written", flush=True)
    return ne + nr


def update() -> int:
    """Exit code: 0 something changed, 9 nothing new, 1 a source failed."""
    from loader import property_az, property_cluster, property_link, property_pwc
    lock = db.only_one("property")
    if lock is None:
        print("property: an update is already running")
        return 3
    conn = db.connect(autocommit=True)      # never idle in a transaction while fetching
    conn.execute("SET lock_timeout = '10s'")
    for s in (DDL, ENTITY_DDL, CHECKS):
        conn.execute(s)
    conn.execute("SET lock_timeout = 0")
    conn.execute("SET statement_timeout = '30min'")
    changed, failed, az = 0, False, 0
    for name, part in [(s, lambda s=s: update_state(conn, s)) for s in SRC] + [("maricopa_sales", lambda: property_az.update(conn)),
                                                                              ("pwc_parcels", lambda: property_pwc.update(conn))]:
        try:
            n = part()
            changed += n
            az += n if name == "maricopa_sales" else 0
        except Exception as e:  # noqa: BLE001 - the other sources still run
            conn.rollback()
            conn.execute("DROP TABLE IF EXISTS _e, _r, _k, _tr, _tn, _p")
            failed = True
            print(f"property: {name} FAILED {type(e).__name__}: {e}", flush=True)
    try:
        if az:
            property_link.run()
        # networks: recomputed at most weekly, and only when rows changed since the last time
        last = last_check(conn, "cluster")
        due = not last or dt.datetime.now(dt.timezone.utc) - last > dt.timedelta(days=6, hours=20)
        moved = conn.execute("SELECT coalesce(sum(changed), 0) FROM property.checks WHERE source <> 'cluster' AND checked_at > coalesce(%s::timestamptz, '-infinity')",
                             (last,)).fetchone()[0]
        if (due and moved) or az:
            property_cluster.run()
            mark(conn, "cluster", 0, None)
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        failed = True
        print(f"property: links/clusters FAILED {type(e).__name__}: {e}", flush=True)
    conn.close()
    lock.close()
    return 1 if failed else (0 if changed else 9)


def status():
    for r in db.connect().execute("SELECT state, count(*), count(*) FILTER (WHERE kind='llc') FROM property.entities GROUP BY 1 ORDER BY 1"):
        print(r)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status", "update"])
    ap.add_argument("--state", choices=list(SRC))
    ap.add_argument("--max-pages", type=int, default=0)
    a = ap.parse_args()
    if a.cmd == "update":
        sys.exit(update())
    status() if a.cmd == "status" else run(a.state, a.max_pages)
