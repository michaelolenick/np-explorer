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
from datetime import datetime, timezone
from pathlib import Path

from loader import db
from loader import fetch as polite   # this module has its own fetch(client, after), so the helper is imported under another name
from loader.property_common import DDL, kind_of, norm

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
        raise RuntimeError(f"PWC fetch failed: {e}")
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


def status():
    print(db.connect().execute("SELECT count(*), count(DISTINCT owner_norm), sum(acres) FROM property.parcels WHERE source=%s", (SOURCE,)).fetchone())


if __name__ == "__main__":
    status() if len(sys.argv) > 1 and sys.argv[1] == "status" else run()
