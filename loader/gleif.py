"""GLEIF Golden Copy: legal entity identifiers (LEI) and parent relationships (owner request 2026-12-07).

Source: https://www.gleif.org/en/lei-data/gleif-golden-copy (CC0 1.0, public domain dedication). Published three times a day, two files:
lei2 (Level 1: who is who, about 3.5 million legal entities) and rr (Level 2: who owns whom, about 495,000 relationship records:
directly and ultimately consolidated by, international branch of, fund managed by). Schema gleif.

Updates are incremental (owner, 2026-12-27): each publish also carries delta files (last day, week, month). The nightly run applies the
smallest delta that covers the time since the last publish applied (gleif.meta hwm_rr, hwm_lei2) and writes only rows that differ.
A deleted relationship arrives with DeletedAt set. The publish listing states the full file's record count; when the table does not
match it (some deletions never appear in a delta), or the gap is over 31 days, that full file is fetched and only the differences written.

  python -m loader.gleif nightly     apply what is new since the last run; exit 9 when GLEIF has published nothing newer
  python -m loader.gleif full        compare both full files with the tables and write the differences
  python -m loader.gleif summarize   parents and gleif.meta counts
  python -m loader.gleif status
"""
from __future__ import annotations

import csv
import io
import json
import sys
import zipfile
from datetime import date, datetime, timedelta, timezone
from itertools import islice
from pathlib import Path

from loader import db, fetch
from loader.source import SourceDown

DIR = Path("/bulk/gleif")
API = "https://goldencopy.gleif.org/api/v2/golden-copies/publishes/{}/latest"
BATCH = 50_000
csv.field_size_limit(1 << 28)
ENT = [("LEI", "lei"), ("Entity.LegalName", "name"), ("Entity.OtherEntityNames.OtherEntityName.1", "other_name"),
       ("Entity.LegalAddress.FirstAddressLine", "street"), ("Entity.LegalAddress.City", "city"), ("Entity.LegalAddress.Region", "region"),
       ("Entity.LegalAddress.Country", "country"), ("Entity.LegalAddress.PostalCode", "postal"),
       ("Entity.HeadquartersAddress.City", "hq_city"), ("Entity.HeadquartersAddress.Region", "hq_region"),
       ("Entity.HeadquartersAddress.Country", "hq_country"), ("Entity.RegistrationAuthority.RegistrationAuthorityID", "ra_id"),
       ("Entity.RegistrationAuthority.RegistrationAuthorityEntityID", "ra_entity_id"), ("Entity.LegalJurisdiction", "jurisdiction"),
       ("Entity.EntityCategory", "category"), ("Entity.LegalForm.EntityLegalFormCode", "legal_form"), ("Entity.EntityStatus", "status"),
       ("Entity.EntityCreationDate", "created"), ("Registration.RegistrationStatus", "reg_status"),
       ("Registration.LastUpdateDate", "updated")]
REL = [("Relationship.StartNode.NodeID", "child"), ("Relationship.EndNode.NodeID", "parent"), ("Relationship.RelationshipType", "type"),
       ("Relationship.RelationshipStatus", "status")]
SPEC = {"rr": ("gleif.relationships", REL, ["child", "parent", "type"]), "lei2": ("gleif.entities", ENT, ["lei"])}
WINDOWS = [(timedelta(days=1), "LastDay"), (timedelta(days=7), "LastWeek"), (timedelta(days=31), "LastMonth")]


def published(kind: str) -> dict:
    # the publish listing is a small JSON file; fetched through fetch.download so --from-archive can read it back without the network.
    # force: GLEIF sends the same ETag (of an empty string) on every publish, so a conditional fetch would keep the first listing forever
    r = fetch.download(API.format(kind), DIR / f"{kind}.publish.json", source="gleif", timeout=60, force=True)
    if r.path is None or not r.path.exists():
        raise RuntimeError(f"gleif: no publish listing for {kind}")
    return json.loads(r.path.read_text())["data"]


def pick_delta(hwm: str | None, latest: str) -> str | None:
    """None: nothing new. 'full': no usable delta. Otherwise the smallest delta covering hwm..latest."""
    if not hwm:
        return "full"
    gap = datetime.fromisoformat(latest) - datetime.fromisoformat(hwm)
    if gap <= timedelta(0):
        return None
    return next((name for span, name in WINDOWS if gap <= span), "full")


def rows(zpath: Path, cols: list[tuple[str, str]]):
    """(values..., deleted) per CSV record in the zip."""
    with zipfile.ZipFile(zpath) as z, z.open(z.namelist()[0]) as raw:
        for row in csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="")):
            yield [(row.get(src) or "").replace("\x00", "").strip() or None for src, _ in cols] + [bool(row.get("DeletedAt"))]


def merge(conn, table: str, cols: list[str], keys: list[str], records, full: bool, changed_into: str | None = None) -> dict:
    """Write only the differences between `records` (values..., deleted) and `table`. full=True: records is the whole dataset,
    so rows it does not hold are deleted. changed_into: temp table that receives keys[0] of every row touched."""
    conn.execute("DROP TABLE IF EXISTS pg_temp.stage")
    conn.execute(f"CREATE TEMP TABLE stage ({', '.join(c + ' text' for c in cols)}, deleted boolean)")
    n = 0
    with conn.cursor() as cur, cur.copy(f"COPY stage ({', '.join(cols)}, deleted) FROM STDIN") as cp:
        for rec in records:
            cp.write_row(rec)
            n += 1
    conn.execute(f"CREATE INDEX ON stage ({', '.join(keys)})")
    conn.execute("ANALYZE stage")
    have = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    if full and n < 0.9 * have:
        raise SourceDown(f"gleif: the full file for {table} has {n:,} rows, the table {have:,}: not applied")
    match = " AND ".join(f"s.{k} = t.{k}" for k in keys)
    rest = [c for c in cols if c not in keys]
    note = (lambda sql: f"WITH x AS ({sql} RETURNING t.{keys[0]} AS k), y AS (INSERT INTO {changed_into} SELECT k FROM x) SELECT count(*) FROM x") \
        if changed_into else (lambda sql: f"WITH x AS ({sql} RETURNING 1) SELECT count(*) FROM x")
    run = lambda sql: conn.execute(note(sql)).fetchone()[0]                                                            # noqa: E731
    out = {"read": n}
    out["deleted"] = run(f"DELETE FROM {table} t USING stage s WHERE s.deleted AND {match}")
    if full:
        out["deleted"] += run(f"DELETE FROM {table} t WHERE NOT EXISTS (SELECT 1 FROM stage s WHERE NOT s.deleted AND {match})")
    out["changed"] = run(f"""UPDATE {table} t SET {', '.join(f'{c} = s.{c}' for c in rest)} FROM stage s
                             WHERE NOT s.deleted AND {match} AND ({', '.join('t.' + c for c in rest)}) IS DISTINCT FROM ({', '.join('s.' + c for c in rest)})""")
    out["added"] = run(f"""INSERT INTO {table} AS t ({', '.join(cols)}) SELECT {', '.join('s.' + c for c in cols)} FROM stage s
                           WHERE NOT s.deleted AND NOT EXISTS (SELECT 1 FROM {table} o WHERE {' AND '.join(f'o.{k} = s.{k}' for k in keys)})""")
    conn.execute("DROP TABLE stage")
    return out


PARENTS = """SELECT r.child, max(CASE WHEN r.type = 'IS_DIRECTLY_CONSOLIDATED_BY' THEN r.parent END) AS direct_parent,
                    max(CASE WHEN r.type = 'IS_ULTIMATELY_CONSOLIDATED_BY' THEN r.parent END) AS ultimate_parent
             FROM gleif.relationships r WHERE r.status = 'ACTIVE' AND r.type IN ('IS_DIRECTLY_CONSOLIDATED_BY', 'IS_ULTIMATELY_CONSOLIDATED_BY')
             {only} GROUP BY r.child"""


def parents(conn, only_table: str | None = None) -> int:
    """Bring gleif.parents up to date in place: every child, or only those listed in temp table `only_table`."""
    pick = lambda col: f"AND {col} IN (SELECT k FROM {only_table})" if only_table else ""                              # noqa: E731
    conn.execute("DROP TABLE IF EXISTS pg_temp.want")
    conn.execute(f"CREATE TEMP TABLE want AS {PARENTS.format(only=pick('r.child'))}")
    conn.execute("CREATE INDEX ON want (child)")
    conn.execute("ANALYZE want")
    same = "w.child = p.child AND w.direct_parent IS NOT DISTINCT FROM p.direct_parent AND w.ultimate_parent IS NOT DISTINCT FROM p.ultimate_parent"
    n = conn.execute(f"DELETE FROM gleif.parents p WHERE NOT EXISTS (SELECT 1 FROM want w WHERE {same}) {pick('p.child')}").rowcount
    n += conn.execute("""INSERT INTO gleif.parents (child, direct_parent, ultimate_parent) SELECT child, direct_parent, ultimate_parent
                         FROM want w WHERE NOT EXISTS (SELECT 1 FROM gleif.parents p WHERE p.child = w.child)""").rowcount
    conn.execute("DROP TABLE want")
    return n


def ensure(conn) -> None:
    conn.execute("SET lock_timeout = '10s'")
    if conn.execute("SELECT to_regclass('gleif.meta') IS NOT NULL").fetchone()[0]:
        conn.commit()
        return
    conn.execute("CREATE SCHEMA IF NOT EXISTS gleif")
    conn.execute(f"CREATE TABLE IF NOT EXISTS gleif.relationships ({', '.join(c + ' text' for _, c in REL)})")
    conn.execute(f"CREATE TABLE IF NOT EXISTS gleif.entities ({', '.join(c + ' text' for _, c in ENT)}, PRIMARY KEY (lei))")
    conn.execute("CREATE TABLE IF NOT EXISTS gleif.parents (child text, direct_parent text, ultimate_parent text)")
    conn.execute("CREATE TABLE IF NOT EXISTS gleif.meta (key text PRIMARY KEY, value text)")
    if not conn.execute("SELECT 1 FROM pg_indexes WHERE schemaname = 'gleif' AND tablename = 'relationships'").fetchone():
        for sql in ("CREATE INDEX ON gleif.relationships (child)", "CREATE INDEX ON gleif.relationships (parent)",
                    "CREATE INDEX ON gleif.parents (child)", "CREATE INDEX ON gleif.parents (direct_parent)",
                    "CREATE INDEX ON gleif.parents (ultimate_parent)", "CREATE INDEX ON gleif.entities (country, region)",
                    "CREATE INDEX ON gleif.entities USING gin (lower(name) gin_trgm_ops)", "CREATE INDEX ON gleif.entities (ra_id, ra_entity_id)"):
            conn.execute(sql)
    conn.commit()


def meta(conn) -> dict:
    return dict(conn.execute("SELECT key, value FROM gleif.meta").fetchall())


def put_meta(conn, **kv) -> None:
    for k, v in kv.items():
        conn.execute("INSERT INTO gleif.meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, str(v)))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def apply(conn, kind: str, info: dict, which: str) -> dict | None:
    """One file (a delta name, or 'full') into its table, committed with the new high-water mark. None: the download was deferred."""
    table, spec, keys = SPEC[kind]
    meta_file = info["full_file"] if which == "full" else info["delta_files"][which]
    url = meta_file["csv"]["url"]
    zpath = DIR / f"{kind}.{which}.csv.zip"
    conn.commit()                                                             # never hold a transaction open while downloading
    # force: never read a copy left on this server from an earlier publish
    r = fetch.download(url, zpath, source="gleif", heavy=which == "full" and kind == "lei2", varies=which != "full", status=print, force=True)
    if r.deferred or r.path is None:
        return None
    conn.execute("SET statement_timeout = '30min'")
    records = rows(r.path, spec)
    out = {}
    # a delta goes in 50,000 records at a time, each its own commit (repeating one is harmless); a full file must be seen whole
    for part in [records] if which == "full" else iter(lambda: list(islice(records, BATCH)), []):
        if kind == "rr":
            conn.execute("DROP TABLE IF EXISTS pg_temp.touched")
            conn.execute("CREATE TEMP TABLE touched (k text)")
        n = merge(conn, table, [c for _, c in spec], keys, part, which == "full", "touched" if kind == "rr" else None)
        if kind == "rr":
            n["parents"] = parents(conn, "touched")
            conn.execute("DROP TABLE touched")
        conn.commit()
        out = {k: out.get(k, 0) + v for k, v in n.items()}
    put_meta(conn, **{f"hwm_{kind}": info["publish_date"]})
    conn.commit()
    print(kind, which, out, flush=True)
    return out


def count(conn, kind: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {SPEC[kind][0]}").fetchone()[0]


def totals(conn) -> None:
    stats = {"n_entities": "SELECT count(*) FROM gleif.entities", "n_us": "SELECT count(*) FROM gleif.entities WHERE country = 'US'",
             "n_relationships": "SELECT count(*) FROM gleif.relationships", "n_with_parent": "SELECT count(*) FROM gleif.parents"}
    put_meta(conn, **{k: conn.execute(s).fetchone()[0] for k, s in stats.items()})


def nightly(full: bool = False) -> int:
    """0: rows written or the mark moved. 9: nothing new."""
    DIR.mkdir(parents=True, exist_ok=True)
    conn = db.only_one("gleif")
    if conn is None:
        print("gleif: already running")
        return 9
    ensure(conn)
    m = meta(conn)
    conn.commit()
    start = f"{m['published']} 00:00:00" if m.get("published") else None   # before the first incremental run: the day last loaded
    moved, wrote, behind = False, 0, False
    for kind in ("rr", "lei2"):
        conn.commit()
        info = published(kind)
        hwm = m.get(f"hwm_{kind}") or start
        if hwm and info["publish_date"] < hwm:                                 # never apply a file older than the last one applied
            print(f"gleif {kind}: listing {info['publish_date']} is older than {hwm}, not applied")
            behind = True
            continue
        which = "full" if full else pick_delta(hwm, info["publish_date"])
        if which is None:
            print(f"gleif {kind}: nothing newer than {hwm}")
            continue
        out = apply(conn, kind, info, which)
        if out is None:
            behind = True
            continue
        moved = True
        wrote += out["added"] + out["changed"] + out["deleted"]
        expect = info["full_file"]["csv"]["record_count"]
        have = count(conn, kind)
        if have != expect and which != "full":
            print(f"gleif {kind}: table {have:,}, GLEIF says {expect:,}: comparing with the full file", flush=True)
            out = apply(conn, kind, info, "full")
            if out is None:
                behind = True                                              # comes back next run: the count will still differ
                put_meta(conn, **{f"hwm_{kind}": hwm})
                conn.commit()
                continue
            wrote += out["added"] + out["changed"] + out["deleted"]
            have = count(conn, kind)
        if have != expect:
            raise RuntimeError(f"gleif {kind}: table {have:,} rows, GLEIF's full file {expect:,}")
        print(f"gleif {kind}: {have:,} rows, same as GLEIF's full file")
        if kind == "lei2":
            put_meta(conn, published=info["publish_date"][:10])
    if wrote:
        totals(conn)
        put_meta(conn, loaded=date.today().isoformat(), loaded_at=now())
    if not behind:
        put_meta(conn, checked=now())
    conn.commit()
    conn.close()
    return 0 if moved else 9


def summarize() -> None:
    conn = db.connect()
    ensure(conn)
    print("parents rows written", parents(conn))
    totals(conn)
    conn.commit()
    print(meta(conn))


def status() -> None:
    conn = db.connect()
    try:
        print(conn.execute("SELECT key, value FROM gleif.meta ORDER BY 1").fetchall())
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print("not loaded", str(e)[:80])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "nightly":
        sys.exit(nightly())
    elif cmd == "full":
        sys.exit(nightly(full=True))
    elif cmd == "summarize":
        summarize()
    else:
        status()
