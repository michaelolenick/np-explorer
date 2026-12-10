"""Prince William County VA parcels (owner, address, deed acreage, deed date) -> property.parcels (owner, 2026-12-10).

Source: county GIS ArcGIS REST OpenData/Parcels (free, 1000 records a request):
https://gisweb.pwcva.gov/arcgis/rest/services/OpenData/OpenData/MapServer/0 . Deed grantor/grantee and price live at the
Circuit Court clerk/recorder and are NOT fetched (hard rule). Polite: one request every 2 s, fixed User-Agent.

    python -m loader.property_pwc run | status
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone

import httpx

from loader import db
from loader.property_common import DDL, kind_of, norm

BASE = "https://gisweb.pwcva.gov/arcgis/rest/services/OpenData/OpenData/MapServer/0"
UA = "FURP-research (+https://furp.org; corrections@furp.org)"
SOURCE = "pwc_parcels"
PAGE = 1000
FIELDS = "objectid,GPIN,ST_NO,ST_NAME,ST_TYPE,CITY,ZIP,RECORD_DATE,DEED_ACREAGE,CAMA_OWNER_CUR,CAMA_ADDRESS2,CAMA_ADDRESS3,CAMA_CITY,CAMA_STATE,CAMA_ZIPCODE,CAMA_USECODE,INSTR_NUM"
COLS = ["source", "county", "state", "parcel_id", "owner", "owner_norm", "owner_addr", "site_address", "site_city", "acres", "land_use", "source_url"]


def fetch(client, after):
    for attempt in range(6):
        try:
            r = client.get(BASE + "/query", params={"where": f"objectid>{after}", "outFields": FIELDS, "orderByFields": "objectid",
                           "resultRecordCount": PAGE, "returnGeometry": "false", "f": "json"}, timeout=90)
            if r.status_code == 200 and "features" in r.json():
                return r.json()["features"]
        except httpx.HTTPError:
            pass
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("PWC fetch failed after retries")


def run():
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    after, total = 0, 0
    with httpx.Client(headers={"User-Agent": UA}) as client:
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
            time.sleep(2)
    print("done", total)


def status():
    print(db.connect().execute("SELECT count(*), count(DISTINCT owner_norm), sum(acres) FROM property.parcels WHERE source=%s", (SOURCE,)).fetchone())


if __name__ == "__main__":
    status() if len(sys.argv) > 1 and sys.argv[1] == "status" else run()
