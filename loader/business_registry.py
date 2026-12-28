"""State business registries: entities, officers and principals, registered agents and other names (DBAs, trade
names), from each state's official free bulk data (owner, 2026-10-23).

Sources (official open-data portals, Socrata SODA API, paged; no login, no CAPTCHA):
  NY  data.ny.gov n9v6-gdp6   active corporations since 1800: entity, agent, chairman (monthly)
  CO  data.colorado.gov 4ykn-tg5h   every entity, all statuses, with agent (daily); u7sb-g482 trade names
  CT  data.ct.gov n7gp-d28j   business master (daily); ka36-64k6 principals; qh2m-n44y registered agents
  OR  data.oregon.gov tckn-sxa6   active entities: principal place, agent, authorized representatives (weekly)
  PA  data.pa.gov xvd7-5r2c   current registrations with their officers and parties (monthly)
  TX  data.texas.gov 9cir-efmm   active franchise taxpayers (the Comptroller's list, with the SOS file number and
      status; the Secretary of State sells its own data); jrea-zgmq sales tax outlets (trade names)
  FL  Sunbiz quarterly corporate file (cordata.zip, fixed width, up to six officers): parsed from
      /bulk/registry/fl/ when the file is there. The state's download server needs a login (published by the state
      for public use), which FURP's automation doesn't enter; the owner places the file.
  IA, DC, AK  free downloadable files (loader/state_files.py); VA  the State Corporation Commission's files on
      data.virginia.gov (loader/virginia_registry.py). All fetched fresh by the weekly run.
  MN  the Secretary of State's business bulk order file (loader/minnesota_registry.py): a one-time file the owner
      requests and drops in /bulk/registry/mn/<date>/, loaded by the nightly run when a newer one is there.

Updates are incremental (owner, 2026-12-27): only rows that differ are written, and entities a source no longer lists are dropped.
  CO, TX (and TX outlets) change row by row: each night only rows whose :updated_at is newer than the last run are asked for.
  NY, CO trade names, CT (all three), OR, PA replace their whole dataset at each refresh: read again only when the portal says the
  data moved, at most weekly. IA, DC, VA, FL and MN are files: read again only when the file is a newer one.
biz_runs keeps, per source, the mark reached (mark), the last successful check (checked) and the last change written (loaded).
lookup() asks the same APIs for a name the local copy doesn't have (a cache miss) and keeps every result.

Usage: .venv/bin/python -m loader.business_registry               nightly; exit 9 when nothing changed, 1 when a source failed
       .venv/bin/python -m loader.business_registry SOURCE ...    compare these Socrata sources in full now
       .venv/bin/python -m loader.business_registry links | lookup NAME
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
import tarfile
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

from loader import db, fetch
from loader.source import Problems, SourceDown

UA = fetch.user_agent()   # only the interactive lookup() below sends its own requests with it
RAW = Path("/bulk/registry")   # <source>/pages/*.json: the Socrata pages as served, also bundled into the raw archive (source "business_registry")
PAGE = 50000
FL_DIR = Path("/bulk/registry/fl")


def _date(v):
    v = (v or "").strip()
    if re.match(r"\d{4}-\d\d-\d\d", v):
        try:
            return dt.date.fromisoformat(v[:10])
        except ValueError:
            return None
    if re.fullmatch(r"\d{8}", v):            # Florida: MMDDYYYY
        try:
            return dt.date(int(v[4:]), int(v[:2]), int(v[2:4]))
        except ValueError:
            return None
    return None


def _join(*parts) -> str | None:
    s = " ".join(p.strip() for p in parts if p and str(p).strip())
    return s or None


def _get_raw(url: str) -> bytes:
    """One page of a state open-data portal's documented SODA API through loader.fetch (paced, retried on 429/5xx, shared User-Agent)."""
    try:
        r = fetch.get(url, headers={"Accept": "application/json"}, timeout=300, crawl=False)
        r.raise_for_status()
        return r.content
    except Exception as e:  # noqa: BLE001
        raise SourceDown(f"no answer: {url[:120]}: {e}")


def _get_json(url: str):
    return json.loads(_get_raw(url))


def socrata(domain: str, dataset: str, where: str | None = None, limit: int | None = None, source: str | None = None,
            order: str = ":id", select: str | None = None):
    """Every row of a Socrata dataset, paged in :id order (stable while the dataset is being updated), or in `order`.
    With source= (a full, unlimited read) the pages are kept in RAW/<source>/pages and bundled into the raw archive;
    with --from-archive they are read back from that bundle and the portal is not asked."""
    if source and not limit and fetch.FROM_ARCHIVE:
        from loader import rawarchive
        d, tar = RAW / source / "pages", RAW / source / "pages.tar"
        rawarchive.restore("business_registry", tar, name=f"{source}.tar", date=fetch.FROM_ARCHIVE)
        d.mkdir(parents=True, exist_ok=True)
        for f in d.glob("*"):
            f.unlink()
        with tarfile.open(tar) as tf:
            tf.extractall(d, filter="data")
        tar.unlink()
        for f in sorted(d.glob("*.json")):
            yield from json.loads(f.read_bytes())
        return
    keep = RAW / source / "pages" if source and not limit else None
    if keep:
        keep.mkdir(parents=True, exist_ok=True)
        for f in keep.glob("*"):
            f.unlink()
    offset, n = 0, 0
    while True:
        q = {"$limit": PAGE if not limit else min(PAGE, limit - offset), "$offset": offset, "$order": order}
        if select:
            q["$select"] = select
        if where:
            q["$where"] = where
        raw = _get_raw(f"https://{domain}/resource/{dataset}.json?" + urllib.parse.urlencode(q))
        n += 1
        if keep:
            (keep / f"{n:04d}.json").write_bytes(raw)
        rows = json.loads(raw)
        yield from rows
        offset += len(rows)
        if len(rows) < q["$limit"] or (limit and offset >= limit):
            break
    if keep:
        fetch.archive_dir("business_registry", keep, name=f"{source}.tar")


# --- per-source row mappers: each returns (entity or None, [people], [names]) --------------------------------------

def _person(name, role, address=None, entity=None):
    return {"name": name, "role": role, "address": address, "is_entity": bool(entity)}


def ny(r):
    e = {"entity_id": r.get("dos_id"), "name": r.get("current_entity_name"), "entity_type": r.get("entity_type"),
         "status": "Active", "formed": _date(r.get("initial_dos_filing_date")),
         "street": _join(r.get("location_address_1"), r.get("location_address_2")) or _join(r.get("dos_process_address_1")),
         "city": r.get("location_city") or r.get("dos_process_city"), "addr_state": r.get("location_state") or r.get("dos_process_state"),
         "zip": r.get("location_zip") or r.get("dos_process_zip"), "agent_name": r.get("registered_agent_name"),
         "agent_address": _join(r.get("registered_agent_address_1"), r.get("registered_agent_city"), r.get("registered_agent_state")),
         "jurisdiction": r.get("jurisdiction")}
    people = [_person(r["chairman_name"], "Chairman or chief executive",
                      _join(r.get("chairman_city"), r.get("chairman_state")))] if r.get("chairman_name") else []
    return e, people, []


def co(r):
    agent = r.get("agentorganizationname") or _join(r.get("agentfirstname"), r.get("agentmiddlename"), r.get("agentlastname"))
    return ({"entity_id": r.get("entityid"), "name": r.get("entityname"), "entity_type": r.get("entitytype"),
             "status": r.get("entitystatus"), "formed": _date(r.get("entityformdate")),
             "street": _join(r.get("principaladdress1"), r.get("principaladdress2")), "city": r.get("principalcity"),
             "addr_state": r.get("principalstate"), "zip": r.get("principalzipcode"), "agent_name": agent,
             "agent_address": _join(r.get("agentprincipaladdress1"), r.get("agentprincipalcity"), r.get("agentprincipalstate")),
             "jurisdiction": r.get("jurisdictonofformation")}, [], [])


def co_names(r):
    return ({"entity_id": r.get("entityid")} if r.get("entityid") else None, [],
            [{"name": r.get("tradenamedescription"), "kind": "Trade name"}] if r.get("tradenamedescription") else [])


def ct(r):
    return ({"entity_id": r.get("id"), "name": r.get("name"), "entity_type": r.get("business_type"),
             "status": _join(r.get("status"), r.get("sub_status") and f"({r['sub_status']})"),
             "formed": _date(r.get("date_registration")), "street": r.get("billingstreet"), "city": r.get("billingcity"),
             "addr_state": r.get("billingstate"), "zip": r.get("billingpostalcode"),
             "jurisdiction": r.get("state_or_territory_formation") or r.get("country_formation")}, [], [])


def ct_principals(r):
    name = r.get("name__c") or _join(r.get("firstname"), r.get("middlename"), r.get("lastname"), r.get("suffix"))
    return ({"entity_id": r.get("business_id")} if r.get("business_id") else None,
            [_person(name, r.get("designation") or "Principal", _join(r.get("business_city"), r.get("business_state")),
                     entity=not r.get("lastname"))] if name else [], [])


def ct_agents(r):
    name = r.get("name__c") or _join(r.get("firstname"), r.get("middlename"), r.get("lastname"))
    return ({"entity_id": r.get("business_id")} if r.get("business_id") else None,
            [_person(name, "Registered agent", _join(r.get("business_city"), r.get("business_state")),
                     entity=not r.get("lastname"))] if name else [], [])


def or_(r):
    kind = r.get("associated_name_type") or ""
    e = {"entity_id": r.get("registry_number"), "name": r.get("business_name"), "entity_type": r.get("entity_type"),
         "status": "Active", "formed": _date(r.get("registry_date")), "jurisdiction": r.get("jurisdiction")}
    if kind == "PRINCIPAL PLACE OF BUSINESS":
        e.update(street=_join(r.get("address"), r.get("address_continued")), city=r.get("city"), addr_state=r.get("state"),
                 zip=r.get("zip"))
    name = r.get("entity_of_record_name") or _join(r.get("first_name"), r.get("middle_name"), r.get("last_name"), r.get("suffix"))
    people = []
    if kind in ("REGISTERED AGENT", "AUTHORIZED REPRESENTATIVE", "PRESIDENT", "SECRETARY", "MEMBER", "MANAGER") and name:
        people.append(_person(name, kind.title(), _join(r.get("city"), r.get("state")), entity=bool(r.get("entity_of_record_name"))))
    return e, people, []


def pa(r):
    name = _join(r.get("first_name"), r.get("middle_name"), r.get("last_name"))
    return ({"entity_id": r.get("filing_number"), "name": r.get("business_name"),
             "entity_type": r.get("typeofbusinessregistration"), "status": "Current", "formed": _date(r.get("creationdate")),
             "street": _join(r.get("address_line1"), r.get("address_line2")), "city": r.get("city"),
             "addr_state": r.get("state"), "zip": r.get("zip")},
            [_person(name, r.get("party_type") or "Party")] if name else [], [])


def tx(r):
    return ({"entity_id": r.get("taxpayer_number"), "name": r.get("taxpayer_name"),
             "entity_type": r.get("taxpayer_organizational_type"),
             "status": _join("Active franchise taxpayer", r.get("sos_status_code") and f"(SOS status {r['sos_status_code']})"),
             "formed": _date(r.get("sos_charter_date")), "street": r.get("taxpayer_address"), "city": r.get("taxpayer_city"),
             "addr_state": r.get("taxpayer_state"), "zip": r.get("taxpayer_zip"),
             "jurisdiction": _join("SOS file", r.get("secretary_of_state_sos_or_coa_file_number"))}, [], [])


def tx_outlets(r):
    on = (r.get("outlet_name") or "").strip()
    return ({"entity_id": r.get("taxpayer_number")} if r.get("taxpayer_number") else None, [],
            [{"name": on, "kind": "Trade name (sales tax outlet)"}] if on and on.upper() != (r.get("taxpayer_name") or "").upper() else [])


# (source, state, domain, dataset, mapper, kind): kind "entities" replaces the state's entities from that source,
# "people" / "names" reload that source's people or names.
SOURCES = [
    ("ny", "NY", "data.ny.gov", "n9v6-gdp6", ny, "entities"),
    ("co", "CO", "data.colorado.gov", "4ykn-tg5h", co, "entities"),
    ("co_names", "CO", "data.colorado.gov", "u7sb-g482", co_names, "names"),
    ("ct", "CT", "data.ct.gov", "n7gp-d28j", ct, "entities"),
    ("ct_principals", "CT", "data.ct.gov", "ka36-64k6", ct_principals, "people"),
    ("ct_agents", "CT", "data.ct.gov", "qh2m-n44y", ct_agents, "people"),
    ("or", "OR", "data.oregon.gov", "tckn-sxa6", or_, "entities"),
    ("pa", "PA", "data.pa.gov", "xvd7-5r2c", pa, "entities"),
    ("tx", "TX", "data.texas.gov", "9cir-efmm", tx, "entities"),
    ("tx_outlets", "TX", "data.texas.gov", "jrea-zgmq", tx_outlets, "names"),
]
NAME_FIELD = {"ny": "current_entity_name", "co": "entityname", "ct": "name", "or": "business_name", "pa": "business_name",
              "tx": "taxpayer_name"}
ECOLS = ["state", "entity_id", "name", "name_core", "entity_type", "status", "formed", "street", "city", "addr_state",
         "zip", "agent_name", "agent_address", "jurisdiction", "source"]


def _flush(conn, state, source, ents, people, names, replace_people=False):
    from app.names import normalize_name
    from loader.recalls import core
    if ents:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS be (LIKE biz_entities INCLUDING DEFAULTS)")
        conn.execute("TRUNCATE be")
        with conn.cursor() as cur, cur.copy(f"COPY be ({', '.join(ECOLS)}) FROM STDIN") as cp:
            for e in ents.values():
                cp.write_row([state, e["entity_id"], (e.get("name") or "")[:500], core(e.get("name"))[:500]] +
                             [(str(e[c])[:500] if e.get(c) is not None and not isinstance(e[c], dt.date) else e.get(c))
                              for c in ECOLS[4:14]] + [source])
        conn.execute(f"""INSERT INTO biz_entities ({', '.join(ECOLS)}, loaded)
                         SELECT {', '.join(ECOLS)}, now() FROM be
                         ON CONFLICT (state, entity_id) DO UPDATE SET
                         {', '.join(f"{c} = coalesce(excluded.{c}, biz_entities.{c})" for c in ECOLS[2:])}, loaded = now()""")
    if people:
        with conn.cursor() as cur, cur.copy("COPY biz_people (state, entity_id, name, name_norm, role, is_entity, address, source) FROM STDIN") as cp:
            for eid, p in people:
                cp.write_row((state, eid, p["name"][:300], None if p["is_entity"] else (normalize_name(p["name"]) or None),
                              (p["role"] or "")[:100], p["is_entity"], (p.get("address") or "")[:300] or None, source))
    if names:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS bn (LIKE biz_names)")
        conn.execute("TRUNCATE bn")
        with conn.cursor() as cur, cur.copy("COPY bn FROM STDIN") as cp:
            for eid, n in names:
                cp.write_row((state, eid, n["name"][:300], core(n["name"])[:300], n["kind"], source))
        conn.execute("INSERT INTO biz_names SELECT * FROM bn ON CONFLICT DO NOTHING")
    conn.commit()


# --- writing only what differs ------------------------------------------------------------------------------------

BATCH = 5000                                   # entities compared and committed at a time
FILE_COLS = ECOLS[2:] + ["ein", "extra"]       # what a state's file sets (provenance is written with a changed row, never compared)
INCREMENTAL = {"co", "tx", "tx_outlets"}
ORDER = {"ny": "dos_id", "co": "entityid", "co_names": "entityid", "ct": "id", "ct_principals": "business_id",
         "ct_agents": "business_id", "or": "registry_number", "pa": "filing_number", "tx": "taxpayer_number",
         "tx_outlets": "taxpayer_number"}
HAS_PEOPLE = {"ny", "or", "pa", "ct_principals", "ct_agents"}


class Diff:
    """One source's rows against biz_entities / biz_people / biz_names, a batch at a time: write only the differences, then
    (when the whole source was read) drop what it no longer lists. keep_old: a column the new row lacks keeps its value."""

    def __init__(self, conn, state, source, *, cols=None, keep_old=False, entities=True, people=False, names=False):
        self.conn, self.state, self.source, self.keep_old = conn, state, source, keep_old
        self.cols = cols if cols is not None else ECOLS[2:]
        self.entities, self.people, self.names = entities, people, names
        self.n = {"added": 0, "changed": 0, "removed": 0, "people": 0, "names": 0}
        conn.execute("SET statement_timeout = '30min'")
        conn.execute("SET lock_timeout = '10s'")
        conn.execute("DROP TABLE IF EXISTS pg_temp.seen")
        conn.execute("CREATE TEMP TABLE seen (eid text)")
        conn.execute("DROP TABLE IF EXISTS pg_temp.wr")
        conn.execute("CREATE TEMP TABLE wr (LIKE biz_entities INCLUDING DEFAULTS)")
        conn.commit()

    @property
    def wrote(self) -> int:
        return sum(self.n.values())

    def batch(self, ents: dict, people: dict | None = None, names: dict | None = None) -> None:
        """ents: id -> {column: value, "provenance": ..}; people: id -> [(name, name_norm, role, is_entity, address)];
        names: id -> {(name, name_core, kind)}. Commits."""
        people, names = people or {}, names or {}
        ids = list(set(ents) | set(people) | set(names))
        if not ids:
            return
        with self.conn.cursor() as cur:
            db.copy_rows(cur, "seen", ["eid"], ((i,) for i in ids))
        if ents:
            self._entities(ents)
        if self.people:
            self._people(ids, people)
        if self.names:
            self._names(ids, names)
        self.conn.commit()

    def _entities(self, ents):
        cols = self.cols
        old = {r[0]: r[1:] for r in self.conn.execute(
            f"SELECT entity_id, {', '.join(cols)} FROM biz_entities WHERE state = %s AND entity_id = ANY(%s)",
            (self.state, list(ents))).fetchall()}
        out = []
        for eid, e in ents.items():
            was = old.get(eid)
            new = [e.get(c) for c in cols]
            if was is not None and self.keep_old:
                new = [w if v is None else v for v, w in zip(new, was)]
            if was is not None and list(was) == new:
                continue
            self.n["added" if was is None else "changed"] += 1
            out.append([self.state, eid, *[json.dumps(v) if c == "extra" and v is not None else v for c, v in zip(cols, new)],
                        e.get("provenance")])
        if not out:
            return
        prov = any(r[-1] for r in out)
        names = ["state", "entity_id", *cols] + (["provenance"] if prov else [])
        self.conn.execute("TRUNCATE wr")
        with self.conn.cursor() as cur:
            db.copy_rows(cur, "wr", names, out if prov else (r[:-1] for r in out))
        self.conn.execute(f"""INSERT INTO biz_entities ({', '.join(names)}, loaded) SELECT {', '.join(names)}, now() FROM wr
                              ON CONFLICT (state, entity_id) DO UPDATE SET
                              {', '.join(f'{c} = excluded.{c}' for c in names[2:])}, loaded = now()""")

    def _people(self, ids, people):
        have: dict = {}
        for r in self.conn.execute("""SELECT entity_id, name, name_norm, role, is_entity, address FROM biz_people
                                      WHERE state = %s AND entity_id = ANY(%s) AND source = %s""",
                                   (self.state, ids, self.source)).fetchall():
            have.setdefault(r[0], Counter())[tuple(r[1:])] += 1
        differ = [i for i in ids if have.get(i, Counter()) != Counter(p[:5] for p in people.get(i, ()))]
        if not differ:
            return
        self.n["people"] += self.conn.execute("DELETE FROM biz_people WHERE state = %s AND entity_id = ANY(%s) AND source = %s",
                                              (self.state, differ, self.source)).rowcount
        with self.conn.cursor() as cur:
            # a sixth item, when a file gives one, is the row's provenance
            self.n["people"] += db.copy_rows(cur, "biz_people", ["state", "entity_id", "name", "name_norm", "role", "is_entity",
                                                                 "address", "source", "provenance"],
                                             ((self.state, i, *p[:5], self.source, p[5] if len(p) > 5 else None)
                                              for i in differ for p in people.get(i, ())))

    def _names(self, ids, names):
        have: dict = {}
        for r in self.conn.execute("""SELECT entity_id, name, name_core, kind FROM biz_names
                                      WHERE state = %s AND entity_id = ANY(%s) AND source = %s""",
                                   (self.state, ids, self.source)).fetchall():
            have.setdefault(r[0], set()).add(tuple(r[1:]))
        for i in ids:
            new, was = names.get(i, set()), have.get(i, set())
            for name, _, kind in was - new:
                self.n["names"] += self.conn.execute("""DELETE FROM biz_names WHERE state = %s AND entity_id = %s AND name = %s
                                                        AND kind = %s AND source = %s""",
                                                     (self.state, i, name, kind, self.source)).rowcount
            for name, ncore, kind in new - was:
                self.n["names"] += self.conn.execute("""INSERT INTO biz_names (state, entity_id, name, name_core, kind, source)
                                                        VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                                                     (self.state, i, name, ncore, kind, self.source)).rowcount

    def gone(self) -> None:
        """Drop what the source no longer lists. Only after every id it lists is in temp table seen."""
        conn = self.conn
        conn.execute("CREATE INDEX IF NOT EXISTS seen_eid ON seen (eid)")
        conn.execute("ANALYZE seen")
        listed = conn.execute("SELECT count(DISTINCT eid) FROM seen").fetchone()[0]
        tables = [t for t, on in (("biz_entities", self.entities), ("biz_people", self.people), ("biz_names", self.names)) if on]
        for table in tables:
            where, args = "source = %s", (self.source,)
            if table != "biz_people":                    # these two are keyed by state first
                where, args = "state = %s AND source = %s", (self.state, self.source)
            if table == tables[0]:
                held = conn.execute(f"SELECT count(DISTINCT entity_id) FROM {table} WHERE {where}", args).fetchone()[0]
                if listed < 0.8 * held:
                    raise RuntimeError(f"{self.source}: the source lists {listed:,}, {held:,} are held; nothing removed")
            ids = [r[0] for r in conn.execute(f"""SELECT DISTINCT entity_id FROM {table} t WHERE {where}
                       AND NOT EXISTS (SELECT 1 FROM seen s WHERE s.eid = t.entity_id)""", args).fetchall()]
            key = {"biz_entities": "removed", "biz_people": "people", "biz_names": "names"}[table]
            for i in range(0, len(ids), BATCH):
                self.n[key] += conn.execute(f"DELETE FROM {table} WHERE {where} AND entity_id = ANY(%s)",
                                            (*args, ids[i:i + BATCH])).rowcount
                conn.commit()
        conn.commit()


def ensure_runs(conn) -> None:
    conn.execute("SET lock_timeout = '10s'")
    have = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'biz_runs'").fetchall()}
    for col, typ in (("mark", "text"), ("checked", "timestamptz"), ("full_read", "timestamptz")):
        if col not in have:
            conn.execute(f"ALTER TABLE biz_runs ADD COLUMN {col} {typ}")
    conn.commit()


def run_row(conn, source) -> dict:
    r = conn.execute("SELECT mark, checked, full_read, loaded FROM biz_runs WHERE source = %s", (source,)).fetchone()
    conn.commit()
    return dict(zip(("mark", "checked", "full_read", "loaded"), r)) if r else {}


def note_run(conn, source, *, mark, rows=None, wrote=0, full=False) -> None:
    """A successful check: the mark reached and, when something was written, the load time."""
    conn.execute("INSERT INTO biz_runs (source, rows) VALUES (%s, %s) ON CONFLICT (source) DO NOTHING", (source, rows))
    conn.execute("""UPDATE biz_runs SET mark = %s, checked = now(), rows = coalesce(%s, rows),
                    loaded = CASE WHEN %s THEN now() ELSE loaded END, full_read = CASE WHEN %s THEN now() ELSE full_read END
                    WHERE source = %s""", (mark, rows, wrote > 0, full, source))
    conn.commit()


# --- the Socrata states -------------------------------------------------------------------------------------------

def mapped(source: str, rows, mapper, kind: str):
    """Batches (entities, people, names) from rows that arrive ordered by the entity id, so one entity is never split."""
    from app.names import normalize_name
    from loader.recalls import core
    ents, people, names, ids, last = {}, {}, {}, set(), None
    for r in rows:
        r = {k: v.strip() if isinstance(v, str) else v for k, v in r.items()}
        e, ps, ns = mapper(r)
        if not e or not e.get("entity_id"):
            continue
        eid = str(e["entity_id"]).strip()
        if eid != last and len(ids) >= BATCH:
            yield ents, people, names
            ents, people, names, ids = {}, {}, {}, set()
        last = eid
        if kind == "entities" and e.get("name"):
            new = {c: (e[c] if isinstance(e[c], dt.date) else str(e[c])[:500]) for c in ECOLS[4:14] if e.get(c) is not None}
            new.update(name=str(e["name"])[:500], name_core=core(e["name"])[:500], source=source)
            ents[eid] = {**ents.get(eid, {}), **new}
            ids.add(eid)
        for p in ps:
            people.setdefault(eid, []).append((p["name"][:300], None if p["is_entity"] else (normalize_name(p["name"]) or None),
                                               (p["role"] or "")[:100], p["is_entity"], (p.get("address") or "")[:300] or None))
            ids.add(eid)
        for x in ns:
            have = names.setdefault(eid, set())
            if not any(h[0] == x["name"][:300] and h[2] == x["kind"] for h in have):
                have.add((x["name"][:300], core(x["name"])[:300], x["kind"]))
            ids.add(eid)
    yield ents, people, names


def load(source: str, status=print, limit: int | None = None, where: str | None = None) -> dict:
    """One Socrata source: the whole dataset (entities it no longer lists are dropped), or only the rows matching `where`."""
    name, state, domain, dataset, mapper, kind = next(s for s in SOURCES if s[0] == source)
    full = not where and not limit
    order = f"{ORDER[name]},:id"
    with db.connect() as conn:
        # keep_old: as the loads before did, a field the portal leaves empty keeps the value held
        d = Diff(conn, state, name, keep_old=True, entities=kind == "entities", people=name in HAS_PEOPLE, names=kind == "names")
        if name == "tx_outlets" and where:                  # a changed taxpayer's outlets are compared all together
            ids = sorted({str(r["taxpayer_number"]).strip() for r in socrata(domain, dataset, where=where, select="taxpayer_number", order=order)
                          if r.get("taxpayer_number")})
            rows = (r for i in range(0, len(ids), 200) for r in socrata(
                domain, dataset, where="taxpayer_number in (%s)" % ", ".join("'%s'" % x.replace("'", "''") for x in ids[i:i + 200]), order=order))
        else:
            rows = socrata(domain, dataset, where=where, limit=limit, source=name if full else None, order=order)
        done, said = 0, 0
        for ents, people, names in mapped(name, rows, mapper, kind):
            d.batch(ents, people, names)
            done += len(set(ents) | set(people) | set(names))
            if done - said >= 500000:
                said = done
                status(f"business registry {name}: {done:,} compared, {d.n}")
        if full:
            d.gone()
    status(f"business registry {name}: {done:,} compared, {d.n}")
    return d.n


def _api(domain: str, dataset: str, **q):
    return _get_json(f"https://{domain}/resource/{dataset}.json?" + urllib.parse.urlencode(q))


def _moved(domain: str, dataset: str) -> str:
    at = _get_json(f"https://{domain}/api/views/{dataset}.json")["rowsUpdatedAt"]
    return dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()


def sweep(source: str, status=print) -> int:
    """Ids only: drop the entities a row-by-row source (TX) has stopped listing, which :updated_at cannot show."""
    _, state, domain, dataset, _, _ = next(s for s in SOURCES if s[0] == source)
    key = ORDER[source]
    ids = {str(r[key]).strip() for r in socrata(domain, dataset, select=key, order=f"{key},:id") if r.get(key)}
    with db.connect() as conn:
        d = Diff(conn, state, source)
        with conn.cursor() as cur:
            db.copy_rows(cur, "seen", ["eid"], ((i,) for i in ids))
        d.gone()
    status(f"business registry {source}: id check, {d.n['removed']:,} no longer listed, removed")
    return d.n["removed"]


def refresh(source: str, status=print) -> int:
    """What is new at one Socrata source since its mark. Returns rows written."""
    name, state, domain, dataset, _, kind = next(s for s in SOURCES if s[0] == source)
    with db.connect() as conn:
        ensure_runs(conn)
        last = run_row(conn, name)
    mark, full_read = last.get("mark"), last.get("full_read") or last.get("loaded")
    age = dt.datetime.now(dt.timezone.utc) - full_read if full_read else dt.timedelta(days=999)
    wrote, full, rows = 0, False, None
    if name in INCREMENTAL:
        if not mark and last.get("loaded"):
            mark = (last["loaded"] - dt.timedelta(days=1)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000")
        top = _api(domain, dataset, **{"$select": "max(:updated_at) as hi, count(*) as n"})[0]
        rows = int(top["n"])
        since = f":updated_at > '{mark[:23]}'" if mark else None
        new = int(_api(domain, dataset, **{"$select": "count(*) as n", "$where": since})[0]["n"]) if since else rows
        if not since or new > rows / 2 or (name == "tx_outlets" and age >= dt.timedelta(days=7)):
            wrote, full = sum(load(name, status).values()), True
        else:
            if new:
                wrote = sum(load(name, status, where=since).values())
            if name == "tx" and age >= dt.timedelta(days=7):
                wrote += sweep(name, status)
                full = True
        mark = top["hi"].rstrip("Z")
        status(f"business registry {name}: {new:,} rows changed at the source, {wrote:,} written")
    else:
        moved = _moved(domain, dataset)
        if not mark and last.get("loaded") and dt.datetime.fromisoformat(moved) < last["loaded"] - dt.timedelta(minutes=20):
            mark = moved                                       # the load already there is newer than the portal's last change
        if mark and moved <= mark:
            status(f"business registry {name}: unchanged at the portal since {moved[:16]}")
        elif mark and age < dt.timedelta(days=6):
            status(f"business registry {name}: portal changed {moved[:16]}; whole dataset, so read weekly (last {full_read:%Y-%m-%d})")
        else:
            wrote, full, mark = sum(load(name, status).values()), True, moved
    with db.connect() as conn:
        note_run(conn, name, mark=mark, rows=rows, wrote=wrote, full=full)
        conn.execute("UPDATE biz_runs SET full_read = coalesce(full_read, %s) WHERE source = %s", (full_read, name))
    return wrote


# --- Florida (a file the owner places) ---------------------------------------------------------------------------

def florida(status=print) -> int:
    """Florida: the quarterly corporate file, when the owner has placed a newer one (loader/florida_registry.py)."""
    from loader import florida_registry
    if not florida_registry.ZIP.exists():
        status("business registry fl: no cordata.zip in /bulk/registry/fl yet")
        return 0
    return florida_registry.update(status=status)


# --- on-demand lookups -------------------------------------------------------------------------------------------

def lookup(name: str, status=print, timeout: float = 6.0) -> int:
    """Ask each state API, in parallel, for entities whose name starts with `name`: only states not asked about this
    name in the last 30 days (biz_lookups), so each lookup happens on a cache miss. Every result is kept."""
    from concurrent.futures import ThreadPoolExecutor
    from loader.recalls import core
    c = core(name)
    if len(c) < 3:
        return 0
    safe = re.sub(r"[^A-Z0-9 &.,'-]", "", name.upper()).strip().replace("'", "''")
    with db.connect() as conn:
        asked = {r[0] for r in conn.execute("""SELECT state FROM biz_lookups WHERE query_core = %s
                                               AND asked > now() - interval '30 days'""", (c,)).fetchall()}
    todo = [s for s in SOURCES if s[5] == "entities" and s[1] not in asked]

    def ask(src):
        source, state, domain, dataset, mapper, kind = src
        q = {"$limit": 200, "$where": f"upper({NAME_FIELD[source]}) like '{safe}%'"}
        url = f"https://{domain}/resource/{dataset}.json?" + urllib.parse.urlencode(q)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
                return src, json.loads(r.read())
        except Exception as e:  # noqa: BLE001
            status(f"lookup {state}: {type(e).__name__}")
            return src, None
    with ThreadPoolExecutor(max_workers=6) as pool:
        answers = list(pool.map(ask, todo))
    found = 0
    with db.connect() as conn:
        for (source, state, domain, dataset, mapper, kind), rows in answers:
            if rows is None:
                continue
            ents, people = {}, []
            for r in rows:
                r = {k: v.strip() if isinstance(v, str) else v for k, v in r.items()}
                e, ps, ns = mapper(r)
                if e and e.get("entity_id") and e.get("name"):
                    eid = str(e["entity_id"]).strip()
                    ents[eid] = {**ents.get(eid, {}), **{k: v for k, v in e.items() if v is not None}}
                    people += [(eid, p) for p in ps]
            _flush(conn, state, source, ents, people, [])
            conn.execute("""INSERT INTO biz_lookups (query_core, state, found) VALUES (%s, %s, %s)
                            ON CONFLICT (query_core, state) DO UPDATE SET asked = now(), found = excluded.found""",
                         (c, state, len(ents)))
            conn.commit()
            found += len(ents)
    return found


# --- links -------------------------------------------------------------------------------------------------------

def links(status=print) -> dict:
    """Entities to nonprofits, Form D issuers, Form ADV advisers, SEC filers and contractors (the same business
    name in the same state, held by one record on each side); officers to people (sec-style: unique full name
    with a middle part, in one of the person's states); other names into the firm alias table."""
    with db.connect() as conn:
        conn.execute("SET work_mem = '256MB'")
        conn.execute("SET lock_timeout = '10s'")
        conn.execute("DROP TABLE IF EXISTS pg_temp.nl")
        conn.execute("CREATE TEMP TABLE nl (LIKE biz_links INCLUDING DEFAULTS INCLUDING INDEXES)")
        conn.execute("""CREATE TEMP TABLE ue AS SELECT name_core, addr_state, min(state) AS state, min(entity_id) AS entity_id
                        FROM biz_entities WHERE name_core <> '' GROUP BY 1, 2 HAVING count(*) = 1""")
        conn.execute("CREATE INDEX ON ue (name_core, addr_state)")
        n = {}
        conn.commit()
        from loader.recalls import core
        # Nonprofits (core computed in Python: organizations has no core column).
        orgs = conn.execute("SELECT ein, name, state FROM organizations WHERE name IS NOT NULL").fetchall()
        conn.execute("CREATE TEMP TABLE oc (ein text, core text, state text)")
        with conn.cursor() as cur, cur.copy("COPY oc FROM STDIN") as cp:
            for ein, name, st in orgs:
                cp.write_row((ein, core(name), st))
        for kind, sql in (
            ("org", "SELECT ein AS key, core, state FROM oc"),
            ("formd", "SELECT DISTINCT ON (cik) cik AS key, NULL AS core, state, issuer_name AS name FROM sec_formd_offerings ORDER BY cik, latest_date DESC"),
            ("adv", "SELECT DISTINCT ON (crd) crd AS key, NULL AS core, state, coalesce(business_name, legal_name) AS name FROM adv_filings WHERE crd IS NOT NULL ORDER BY crd, submitted DESC NULLS LAST"),
            ("sec", "SELECT DISTINCT ON (cik) cik AS key, NULL AS core, NULL AS state, name FROM sec_fin_subs ORDER BY cik, filed DESC"),
        ):
            rows = conn.execute(sql).fetchall()
            conn.execute("DROP TABLE IF EXISTS lk")
            conn.execute("CREATE TEMP TABLE lk (key text, core text, state text)")
            with conn.cursor() as cur, cur.copy("COPY lk FROM STDIN") as cp:
                for r in rows:
                    c = r[1] if kind == "org" else core(r[3])
                    if c:
                        cp.write_row((str(r[0]), c, r[2]))
            if kind == "sec":      # SEC filers have no state here: the name must be unique nationally
                cnt = conn.execute("""INSERT INTO nl SELECT e.state, e.entity_id, 'sec', lk.key, 'business name'
                                      FROM lk JOIN (SELECT name_core, min(state) AS state, min(entity_id) AS entity_id
                                                    FROM biz_entities GROUP BY 1 HAVING count(*) = 1) e ON e.name_core = lk.core
                                      ON CONFLICT DO NOTHING""").rowcount
            else:
                cnt = conn.execute(f"""INSERT INTO nl SELECT ue.state, ue.entity_id, '{kind}', lk.key, 'business name and state'
                                       FROM lk JOIN ue ON ue.name_core = lk.core AND ue.addr_state = lk.state
                                       ON CONFLICT DO NOTHING""").rowcount
            n[kind] = cnt
            conn.commit()                   # short transactions: the site shares this database
        # Florida publishes each entity's EIN (FEI number): the same EIN as a nonprofit is an exact match.
        n["org_ein"] = conn.execute("""INSERT INTO nl SELECT e.state, e.entity_id, 'org', o.ein, 'EIN (EXACT)'
                                       FROM biz_entities e JOIN organizations o ON o.ein = e.ein
                                       WHERE e.ein IS NOT NULL
                                       ON CONFLICT (state, entity_id, kind, key) DO UPDATE SET how = excluded.how""").rowcount
        conn.commit()
        n["person"] = conn.execute("""INSERT INTO nl SELECT DISTINCT ON (p.state, p.entity_id, u.id) p.state, p.entity_id, 'person', u.id::text, 'officer name and state'
                                      FROM biz_people p JOIN (SELECT name_norm, min(id) AS id, min(states) AS states FROM person_clusters
                                                              WHERE NOT is_institution AND name_norm ~ '^\\S+ \\S+ \\S+'
                                                              GROUP BY 1 HAVING count(*) = 1) u ON u.name_norm = p.name_norm
                                      JOIN biz_entities e ON e.state = p.state AND e.entity_id = p.entity_id
                                      WHERE NOT p.is_entity AND coalesce(e.addr_state, e.state) = ANY(u.states)
                                      ON CONFLICT DO NOTHING""").rowcount
        conn.execute("ANALYZE nl")
        cols = [r[0] for r in conn.execute("""SELECT attname FROM pg_attribute WHERE attrelid = 'biz_links'::regclass
                                               AND attnum > 0 AND NOT attisdropped ORDER BY attnum""").fetchall()]
        rest = [c for c in cols if c not in ("state", "entity_id", "kind", "key")]
        same = "n.state = t.state AND n.entity_id = t.entity_id AND n.kind = t.kind AND n.key = t.key"
        conn.execute(f"DELETE FROM biz_links t WHERE NOT EXISTS (SELECT 1 FROM nl n WHERE {same})")
        conn.execute(f"""INSERT INTO biz_links AS t ({', '.join(cols)}) SELECT {', '.join(cols)} FROM nl
                         ON CONFLICT (state, entity_id, kind, key) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in rest)}
                         WHERE ({', '.join('t.' + c for c in rest)}) IS DISTINCT FROM ({', '.join('excluded.' + c for c in rest)})""")
        conn.commit()
        # Other names into the firm alias table, so a trade-name search finds the registered business.
        conn.execute("DROP TABLE IF EXISTS pg_temp.na")
        conn.execute("""CREATE TEMP TABLE na AS SELECT DISTINCT ON (name_core, state || ':' || entity_id) name_core AS alias_norm,
                        name AS alias, 'biz'::text AS kind, state || ':' || entity_id AS key, kind AS source
                        FROM biz_names WHERE name_core <> ''  """)
        conn.execute("CREATE INDEX ON na (alias_norm, key)")
        conn.execute("ANALYZE na")
        conn.execute("""DELETE FROM sec_firm_aliases t WHERE t.kind = 'biz' AND NOT EXISTS
                        (SELECT 1 FROM na n WHERE n.alias_norm = t.alias_norm AND n.key = t.key AND n.alias = t.alias AND n.source = t.source)""")
        n["aliases"] = conn.execute("""INSERT INTO sec_firm_aliases (alias_norm, alias, kind, key, source)
                                       SELECT alias_norm, alias, kind, key, source FROM na ON CONFLICT DO NOTHING""").rowcount
        conn.commit()
        for t in ("biz_entities", "biz_people", "biz_names", "biz_links"):
            conn.execute(f"ANALYZE {t}")
        conn.commit()
    status("business registry links: " + ", ".join(f"{k} {v:,}" for k, v in n.items()))
    return n


def run(status=print) -> int:
    """The nightly run. 0: something changed. 9: nothing did. 75: a source is down. 1: something failed."""
    lock = db.only_one("business_registry")
    if lock is None:
        status("business registry: already running")
        return 9
    wrote, bad = 0, Problems("business registry", status)

    def step(label, fn):
        nonlocal wrote
        try:
            wrote += fn() or 0
        except Exception as e:  # noqa: BLE001 - one state failing doesn't stop the rest
            bad.add(label, e)

    with lock:
        ensure_runs(lock)
        # States published as downloadable files (loader/state_files.py, loader/virginia_registry.py): read when newer.
        from loader import state_files, virginia_registry
        for s in SOURCES:
            step(s[0], lambda: refresh(s[0], status))
        step("fl", lambda: florida(status))
        step("va", lambda: virginia_registry.update(status))
        from loader import alaska
        step("alaska files", lambda: alaska.place(status) and 0)          # files the owner downloaded, before "ak" reads them
        for st in state_files.SOURCES:
            step(st, lambda: state_files.update(st, status))
        step("alaska licenses", lambda: alaska.update(status))
        last = run_row(lock, "links")
        if wrote and (not last.get("loaded") or dt.datetime.now(dt.timezone.utc) - last["loaded"] >= dt.timedelta(days=6)):
            step("links", lambda: links(status) and 0)
            if "links" not in bad.failed and "links" not in bad.down:
                note_run(lock, "links", mark=None, wrote=1)
    status(f"business registry: {wrote:,} rows written" + (f"; not read: {', '.join([*bad.failed, *bad.down])}" if bad else ""))
    return bad.code(wrote)


if __name__ == "__main__":
    args = sys.argv[1:] or ["run"]
    if args[0] == "lookup":
        print(lookup(" ".join(args[1:])))
    elif args == ["run"]:
        sys.exit(run())
    else:
        for a in args:
            if a in {s[0] for s in SOURCES}:
                load(a)
            else:
                globals()[a]()
