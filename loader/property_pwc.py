"""Prince William County VA parcels (owner, address, deed acreage, deed date) -> property.parcels (owner, 2026-12-10).

Source: county GIS ArcGIS REST OpenData/Parcels (free, 1000 records a request):
https://gisweb.pwcva.gov/arcgis/rest/services/OpenData/OpenData/MapServer/0 . Deed grantor/grantee and price live at the
Circuit Court clerk/recorder and are NOT fetched (hard rule). Polite: through loader.fetch (one request at a time, paced, shared User-Agent); the pages are kept in /bulk/property/pwc/pages and the raw archive.

    python -m loader.property_pwc run | status
"""
from __future__ import annotations

import json
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from loader import db
from loader import fetch as polite   # this module has its own fetch(client, after), so the helper is imported under another name
from loader.property_common import DDL, kind_of, norm
from loader.source import SourceDown

BASE = "https://gisweb.pwcva.gov/arcgis/rest/services/OpenData/OpenData/MapServer/0"
PAGES = Path("/bulk/property/pwc/pages")
SOURCE = "pwc_parcels"
PAGE = 1000
FIELDS = "objectid,GPIN,ST_NO,ST_NAME,ST_TYPE,CITY,ZIP,RECORD_DATE,DEED_ACREAGE,CAMA_OWNER_CUR,CAMA_ADDRESS2,CAMA_ADDRESS3,CAMA_CITY,CAMA_STATE,CAMA_ZIPCODE,CAMA_USECODE,INSTR_NUM"
COLS = ["source", "county", "state", "parcel_id", "owner", "owner_norm", "owner_addr", "site_address", "site_city", "acres", "land_use", "source_url"]


def fetch(client, after):
    """One page of parcels (client is unused, kept for the old signature). Live: the county's ArcGIS REST API through loader.fetch, the
    page kept in PAGES; with --from-archive: the same page read back from the restored bundle."""
    f = PAGES / f"{after:09d}.json"
    if polite.FROM_ARCHIVE:
        return json.loads(f.read_bytes()) if f.exists() else []
    try:
        r = polite.get(BASE + "/query", params={"where": f"objectid>{after}", "outFields": FIELDS, "orderByFields": "objectid",
                       "resultRecordCount": PAGE, "returnGeometry": "false", "f": "json"}, timeout=90, crawl=False)   # documented REST API
        r.raise_for_status()
        feats = r.json()["features"]
    except Exception as e:  # noqa: BLE001
        raise SourceDown(f"PWC fetch failed: {e}")
    f.write_bytes(json.dumps(feats).encode())
    return feats


def _restore_pages():
    from loader import rawarchive
    tar = PAGES.parent / "pages.tar"
    rawarchive.restore(SOURCE, tar, name="pages.tar", date=polite.FROM_ARCHIVE)
    for x in PAGES.glob("*"):
        x.unlink()
    with tarfile.open(tar) as tf:
        tf.extractall(PAGES, filter="data")
    tar.unlink()


def run():
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    after, total = 0, 0
    PAGES.mkdir(parents=True, exist_ok=True)
    if polite.FROM_ARCHIVE:
        _restore_pages()
    else:
        for x in PAGES.glob("*"):
            x.unlink()
    client = None
    while True:
        feats = fetch(client, after)
        if not feats:
            break
        rows = []
        for f in feats:
            a = f["attributes"]
            after = max(after, a["objectid"])
            if not a.get("GPIN"):
                continue
            owner = (a.get("CAMA_OWNER_CUR") or "").strip()
            addr = " ".join(str(x).strip() for x in (a.get("CAMA_ADDRESS2"), a.get("CAMA_ADDRESS3"), a.get("CAMA_CITY"), a.get("CAMA_STATE"), a.get("CAMA_ZIPCODE")) if x and str(x).strip())
            site = " ".join(str(x).strip() for x in (a.get("ST_NO"), a.get("ST_NAME"), a.get("ST_TYPE")) if x and str(x).strip())
            rows.append((SOURCE, "Prince William", "VA", a["GPIN"].strip(), owner, norm(owner), addr, site, a.get("CITY"), a.get("DEED_ACREAGE"), a.get("CAMA_USECODE"), BASE + "?f=html"))
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE _p (LIKE property.parcels INCLUDING DEFAULTS) ON COMMIT DROP")
            db.copy_rows(cur, "_p", COLS, rows)
            cols = ", ".join(COLS)
            cur.execute(f"""INSERT INTO property.parcels ({cols}) SELECT DISTINCT ON (source, parcel_id) {cols} FROM _p
                ON CONFLICT (source, parcel_id) DO UPDATE SET owner=EXCLUDED.owner, owner_norm=EXCLUDED.owner_norm, owner_addr=EXCLUDED.owner_addr,
                site_address=EXCLUDED.site_address, acres=EXCLUDED.acres, land_use=EXCLUDED.land_use, retrieved_at=now()""")
        conn.commit()
        total += len(rows)
        print(f"{total:,} parcels (objectid {after})", flush=True)
    polite.archive_dir(SOURCE, PAGES, name="pages.tar")
    print("done", total)


def parcel_rows(feats):
    for f in feats:
        a = f["attributes"]
        if not a.get("GPIN"):
            continue
        owner = (a.get("CAMA_OWNER_CUR") or "").strip()
        addr = " ".join(str(x).strip() for x in (a.get("CAMA_ADDRESS2"), a.get("CAMA_ADDRESS3"), a.get("CAMA_CITY"), a.get("CAMA_STATE"), a.get("CAMA_ZIPCODE")) if x and str(x).strip())
        site = " ".join(str(x).strip() for x in (a.get("ST_NO"), a.get("ST_NAME"), a.get("ST_TYPE")) if x and str(x).strip())
        yield (SOURCE, "Prince William", "VA", a["GPIN"].strip(), owner, norm(owner), addr, site, a.get("CITY"), a.get("DEED_ACREAGE"), a.get("CAMA_USECODE"), BASE + "?f=html")


EVERY_DAYS = 7
UPD = ("owner", "owner_norm", "owner_addr", "site_address", "acres", "land_use")


def update(conn) -> int:
    """Once a week: read the layer (no reliable change date for owners) and write only the parcels that differ. Returns rows written."""
    from loader.property_registry import last_check, mark
    last = last_check(conn, SOURCE)
    if last and datetime.now(timezone.utc) - last < timedelta(days=EVERY_DAYS, hours=-4):
        return 0
    PAGES.mkdir(parents=True, exist_ok=True)
    after, got = 0, {}
    while True:
        feats = fetch(None, after)
        if not feats:
            break
        after = max(f["attributes"]["objectid"] for f in feats)
        for row in parcel_rows(feats):
            got.setdefault(row[3], row)
    held = conn.execute("SELECT count(*) FROM property.parcels WHERE source = %s", (SOURCE,)).fetchone()[0]
    if len(got) < 0.8 * held:
        raise RuntimeError(f"pwc: only {len(got):,} parcels read, {held:,} held; nothing changed")
    cols = ", ".join(COLS)
    conn.execute("CREATE TEMP TABLE _p (LIKE property.parcels INCLUDING DEFAULTS)")
    with conn.cursor() as cur:
        db.copy_rows(cur, "_p", COLS, got.values())
    n = conn.execute(f"""INSERT INTO property.parcels ({cols}) SELECT {cols} FROM _p
        ON CONFLICT (source, parcel_id) DO UPDATE SET {', '.join(f'{c} = EXCLUDED.{c}' for c in UPD)}, retrieved_at = now()
        WHERE ({', '.join('property.parcels.' + c for c in UPD)}) IS DISTINCT FROM ({', '.join('EXCLUDED.' + c for c in UPD)})""").rowcount
    conn.execute("DROP TABLE _p")
    mark(conn, SOURCE, n, None, f"{len(got)} parcels at the source")
    print(f"property_pwc: {len(got):,} parcels read, {n:,} written", flush=True)
    return n


def status():
    print(db.connect().execute("SELECT count(*), count(DISTINCT owner_norm), sum(acres) FROM property.parcels WHERE source=%s", (SOURCE,)).fetchone())


if __name__ == "__main__":
    status() if len(sys.argv) > 1 and sys.argv[1] == "status" else run()
