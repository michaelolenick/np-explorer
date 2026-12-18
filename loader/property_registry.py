"""State business-registry open data -> property.entities / property.entity_roles (owner, 2026-12-10).

Free Socrata portals, through loader.fetch (one request at a time, paced, shared User-Agent; pages kept in /bulk/property/registry/<state> and the raw archive), resumable by offset, idempotent upserts:
  CO  https://data.colorado.gov/Business/Business-Entities-in-Colorado/4ykn-tg5h  (public domain; registered agent, addresses)
  OR  https://data.oregon.gov  tckn-sxa6 Active Businesses - ALL (registered agent / authorized rep rows; license not stated)
  NY  https://data.ny.gov      n9v6-gdp6 Active Corporations (DOS process, registered agent, chairman; license not stated)
No state here lists LLC members or managers; clustering rests on agent, address and filing date (deterministic only).
Iowa moved off Socrata (ez5t-3qay no longer resolves, 2026-12-10): not loaded, flagged for the owner.

    python -m loader.property_registry run --state CO|OR|NY [--max-pages N]
    python -m loader.property_registry status
"""
from __future__ import annotations

import argparse
import json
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


def status():
    for r in db.connect().execute("SELECT state, count(*), count(*) FILTER (WHERE kind='llc') FROM property.entities GROUP BY 1 ORDER BY 1"):
        print(r)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--state", choices=list(SRC))
    ap.add_argument("--max-pages", type=int, default=0)
    a = ap.parse_args()
    status() if a.cmd == "status" else run(a.state, a.max_pages)
