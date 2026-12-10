"""Maricopa County AZ assessor: Sales Affidavits (grantor, grantee, price, deed) -> property.transfers (owner, 2026-12-10).

Source: https://mcassessor.maricopa.gov/page/data_sales/ (free, no login; assessor disclaimer: as-is). Hub item
f3484c72a938497286adc4e5de7e9963, a pipe-delimited ZIP updated monthly, last-recorded sale per parcel. Fixed User-Agent.
Commercial-purpose users should file the assessor's Commercial Purpose request form (owner to file).

    python -m loader.property_az run [--file PATH] [--no-download]
    python -m loader.property_az status
"""
from __future__ import annotations

import argparse
import csv
import zipfile
from datetime import date
from pathlib import Path

from loader import db
from loader.property_common import DDL, kind_of, norm

ITEM = "f3484c72a938497286adc4e5de7e9963"
URL = f"https://www.arcgis.com/sharing/rest/content/items/{ITEM}/data"
PAGE = "https://mcassessor.maricopa.gov/page/data_sales/"
UA = "FURP-research (+https://furp.org; corrections@furp.org)"
DIR = Path("/bulk/property/maricopa")
SOURCE = "maricopa_sales"
COLS = ["source", "county", "state", "parcel_id", "sale_date", "price", "deed_no", "deed_date", "ptype", "site_address", "site_city", "site_zip",
        "grantor", "grantor_norm", "grantor_addr", "grantee", "grantee_norm", "grantee_addr", "grantee_kind", "source_url"]


def _mmyyyy(s):
    s = (s or "").strip()
    return date(int(s[2:6]), int(s[:2]), 1) if len(s) == 6 and s.isdigit() and 1 <= int(s[:2]) <= 12 else None


def _mmddyyyy(s):
    s = (s or "").strip()
    try:
        return date(int(s[4:8]), int(s[:2]), int(s[2:4])) if len(s) == 8 and s.isdigit() else None
    except ValueError:
        return None


def _addr(*p):
    return " ".join(x.strip() for x in p if x and x.strip())


def rows(fh):
    for r in csv.DictReader(fh, delimiter="|"):
        pid = (r.get("PARCELNUMBER") or "").strip()
        if not pid:
            continue
        try:
            price = float(r["SALEPRICE"]) if (r.get("SALEPRICE") or "").strip() else None
        except ValueError:
            price = None
        gor, gee = (r.get("GRANTOROWNERNAME") or "").strip(), (r.get("GRANTEEOWNERNAME") or "").strip()
        yield (SOURCE, "Maricopa", "AZ", pid, _mmyyyy(r.get("SALEDATE_MMYYYY")), price, (r.get("DEEDNUMBER") or "").strip(),
               _mmddyyyy(r.get("DEEDDATE_MMDDYYYY")), (r.get("PROPERTYTYPEDESCRIPTION") or "").strip(),
               (r.get("SITUSADDRESS") or "").strip(), (r.get("SITUSCITY") or "").strip(), (r.get("SITUSZIP") or "").strip(),
               gor, norm(gor), _addr(r.get("GRANTORADDRESSLINE1"), r.get("GRANTORADDRESSLINE2"), r.get("GRANTORCITY"), r.get("GRANTORSTATE"), r.get("GRANTORZIP")),
               gee, norm(gee), _addr(r.get("GRANTEEADDRESSLINE1"), r.get("GRANTEEADDRESSLINE2"), r.get("GRANTEECITY"), r.get("GRANTEESTATE"), r.get("GRANTEEZIP")),
               kind_of(gee), PAGE)


def download():
    import httpx
    DIR.mkdir(parents=True, exist_ok=True)
    z = DIR / "sales.zip"
    with httpx.stream("GET", URL, headers={"User-Agent": UA}, follow_redirects=True, timeout=300) as r:
        r.raise_for_status()
        with open(z, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    with zipfile.ZipFile(z) as zf:
        zf.extractall(DIR)
    return DIR / "Data" / "Sales_Affidavits.txt"


def run(path, no_download):
    f = Path(path) if path else (DIR / "Data" / "Sales_Affidavits.txt" if no_download else download())
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    cur = conn.cursor()
    cur.execute("CREATE TEMP TABLE _tr (LIKE property.transfers INCLUDING DEFAULTS) ON COMMIT DROP")
    with open(f, encoding="latin-1", newline="") as fh:
        n = db.copy_rows(cur, "_tr", COLS, rows(fh))
    cols = ", ".join(COLS)
    cur.execute(f"""INSERT INTO property.transfers ({cols})
        SELECT DISTINCT ON (source, parcel_id, deed_no, sale_date) {cols} FROM _tr
        ON CONFLICT (source, parcel_id, deed_no, sale_date) DO UPDATE SET price = EXCLUDED.price, grantor = EXCLUDED.grantor,
        grantor_norm = EXCLUDED.grantor_norm, grantee = EXCLUDED.grantee, grantee_norm = EXCLUDED.grantee_norm,
        grantee_addr = EXCLUDED.grantee_addr, grantee_kind = EXCLUDED.grantee_kind, retrieved_at = now()""")
    conn.commit()
    print(f"read {n:,} rows from {f}")
    return n


def status():
    conn = db.connect()
    print(conn.execute("SELECT count(*), count(*) FILTER (WHERE grantee_kind='llc'), min(sale_date), max(sale_date) FROM property.transfers WHERE source=%s", (SOURCE,)).fetchone())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--file")
    ap.add_argument("--no-download", action="store_true")
    a = ap.parse_args()
    status() if a.cmd == "status" else run(a.file, a.no_download)
