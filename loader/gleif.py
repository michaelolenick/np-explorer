"""GLEIF Golden Copy: legal entity identifiers (LEI) and parent relationships (owner request 2026-12-07).

Source: https://www.gleif.org/en/lei-data/gleif-golden-copy (CC0 1.0, public domain dedication). Two daily files, kept in /bulk/gleif:
lei2 (Level 1: who is who, about 3.5 million legal entities) and rr (Level 2: who owns whom, about 495,000 relationship records:
directly and ultimately consolidated by, international branch of, fund managed by). Schema gleif, built beside the live tables and swapped.

  python -m loader.gleif download    fetch both CSV zips when GLEIF has a newer publish (state in /bulk/gleif/published.txt)
  python -m loader.gleif load        rebuild gleif.entities and gleif.relationships
  python -m loader.gleif summarize   parents, subsidiary counts, gleif.meta
  python -m loader.gleif nightly     download; when something new arrived: load and summarize (the files are large: run weekly)
"""
from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

from loader import db, fetch

DIR = Path("/bulk/gleif")
API = "https://goldencopy.gleif.org/api/v2/golden-copies/publishes/{}/latest"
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


def published(kind: str) -> tuple[str, str]:
    # the publish listing is a small JSON file; fetched through fetch.download so --from-archive can read it back without the network
    r = fetch.download(API.format(kind), DIR / f"{kind}.publish.json", source="gleif", timeout=60)
    if r.path is None or not r.path.exists():
        raise RuntimeError(f"gleif: no publish listing for {kind}")
    d = json.loads(r.path.read_text())["data"]
    return d["publish_date"], d["full_file"]["csv"]["url"]


def download() -> bool:
    DIR.mkdir(parents=True, exist_ok=True)
    state = DIR / "published.txt"
    seen = json.loads(state.read_text()) if state.exists() else {}
    changed = False
    for kind in ("rr", "lei2"):
        when, url = published(kind)
        if seen.get(kind) == when and (DIR / kind).exists():
            continue
        zpath = DIR / f"{kind}.csv.zip"
        r = fetch.download(url, zpath, source="gleif", heavy=True, status=print)
        if r.deferred:
            print("gleif:", kind, "download deferred to a quieter hour; nothing new this run", flush=True)
            continue
        if r.path is None or not r.path.exists():
            continue
        (DIR / kind).mkdir(exist_ok=True)
        for old in (DIR / kind).glob("*.csv"):
            old.unlink()
        subprocess.run(["unzip", "-q", "-o", str(zpath), "-d", str(DIR / kind)], check=True)
        seen[kind] = when
        changed = True
        print("downloaded", kind, when, flush=True)
    state.write_text(json.dumps(seen))
    return changed


def _csv(kind: str) -> Path:
    return next((DIR / kind).glob("*.csv"))


def _build(conn, table: str, cols: list[tuple[str, str]], path: Path, extra_sql: list[str]) -> int:
    new = f"gleif.{table}_new"
    conn.execute(f"DROP TABLE IF EXISTS {new}")
    conn.execute(f"CREATE TABLE {new} ({', '.join(c + ' text' for _, c in cols)})")
    n = 0
    with open(path, newline="", encoding="utf-8", errors="replace") as f, conn.cursor() as cur:
        rd = csv.DictReader(f)
        names = [c for _, c in cols]
        with cur.copy(f"COPY {new} ({', '.join(names)}) FROM STDIN") as cp:
            for row in rd:
                cp.write_row([((row.get(src) or "").replace("\x00", "").strip() or None) for src, _ in cols])
                n += 1
                if n % 500000 == 0:
                    print(table, n, flush=True)
    for sql in extra_sql:
        conn.execute(sql.format(t=new))
    conn.commit()
    with conn.transaction():
        conn.execute(f"DROP TABLE IF EXISTS gleif.{table}")
        conn.execute(f"ALTER TABLE {new} RENAME TO {table}")
    return n


def load() -> None:
    conn = db.connect()
    conn.execute("CREATE SCHEMA IF NOT EXISTS gleif")
    conn.commit()
    print("relationships", _build(conn, "relationships", REL, _csv("rr"), [
        "CREATE INDEX ON {t} (child)", "CREATE INDEX ON {t} (parent)"]), flush=True)
    print("entities", _build(conn, "entities", ENT, _csv("lei2"), [
        "ALTER TABLE {t} ADD PRIMARY KEY (lei)", "CREATE INDEX ON {t} (country, region)",
        "CREATE INDEX ON {t} USING gin (lower(name) gin_trgm_ops)", "CREATE INDEX ON {t} (ra_id, ra_entity_id)"]), flush=True)


def summarize() -> None:
    conn = db.connect()
    conn.execute("DROP TABLE IF EXISTS gleif.parents_new")
    conn.execute("""CREATE TABLE gleif.parents_new AS
        SELECT r.child, max(CASE WHEN r.type = 'IS_DIRECTLY_CONSOLIDATED_BY' THEN r.parent END) AS direct_parent,
               max(CASE WHEN r.type = 'IS_ULTIMATELY_CONSOLIDATED_BY' THEN r.parent END) AS ultimate_parent
        FROM gleif.relationships r WHERE r.status = 'ACTIVE' AND r.type IN ('IS_DIRECTLY_CONSOLIDATED_BY', 'IS_ULTIMATELY_CONSOLIDATED_BY')
        GROUP BY r.child""")
    conn.execute("CREATE INDEX ON gleif.parents_new (child)")
    conn.execute("CREATE INDEX ON gleif.parents_new (direct_parent)")
    conn.execute("CREATE INDEX ON gleif.parents_new (ultimate_parent)")
    conn.commit()
    with conn.transaction():
        conn.execute("DROP TABLE IF EXISTS gleif.parents")
        conn.execute("ALTER TABLE gleif.parents_new RENAME TO parents")
    conn.execute("CREATE TABLE IF NOT EXISTS gleif.meta (key text PRIMARY KEY, value text)")
    stats = {"n_entities": "SELECT count(*) FROM gleif.entities", "n_us": "SELECT count(*) FROM gleif.entities WHERE country = 'US'",
             "n_relationships": "SELECT count(*) FROM gleif.relationships", "n_with_parent": "SELECT count(*) FROM gleif.parents"}
    for k, sql in stats.items():
        conn.execute("INSERT INTO gleif.meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                     (k, str(conn.execute(sql).fetchone()[0])))
    seen = DIR / "published.txt"
    pub = json.loads(seen.read_text()).get("lei2", "") if seen.exists() else ""
    for k, v in (("published", pub[:10]), ("loaded", date.today().isoformat())):
        conn.execute("INSERT INTO gleif.meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, v))
    conn.commit()
    print({k: conn.execute(s).fetchone()[0] for k, s in stats.items()})


def status() -> None:
    conn = db.connect()
    try:
        print(conn.execute("SELECT key, value FROM gleif.meta ORDER BY 1").fetchall())
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print("not loaded", str(e)[:80])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "download":
        download()
    elif cmd == "load":
        load()
    elif cmd == "summarize":
        summarize()
    elif cmd == "nightly":
        if download():
            load()
            summarize()
    else:
        status()
