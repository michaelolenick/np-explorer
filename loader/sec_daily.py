"""Insider filings (Forms 3, 4, 5) and Form D offerings, day by day (owner, 2026-12-27: "ALWAYS keep FURP to date. Short daily checks so there's
never too much to upload at once").

The SEC's structured data sets (loader/sec_bulk.py) come out once a quarter, weeks after it ends, so these tables ran up to four months behind.
This fills the days since the last quarterly set: EDGAR's daily index (https://www.sec.gov/Archives/edgar/daily-index/) lists each day's filings,
and each filing's own XML has the same fields. About 1,300 filings a day, read through loader.fetch (declared User-Agent, SEC pace). When a
quarterly set arrives, sec_bulk replaces these rows by accession number.

Checked against the September 29, 2026 rows of the quarterly set: the same, except that prices keep all their decimals here (the set rounds to
cents) and names are right here (the set copies one person's middle name onto the next person who has none).

A day is recorded in sec_runs (dataset 'edgar-day') when every filing on it was read; filings already held are skipped, so a run can stop anywhere.

  python -m loader.sec_daily            every finished day not loaded yet, then the tables built from them
  python -m loader.sec_daily load       the days only
"""
from __future__ import annotations

import datetime as dt
import re
import sys
import time
import xml.etree.ElementTree as ET

from app.names import normalize_name
from loader import db, fetch
from loader.sec_bulk import _d, _n, _s, owner_name_norm

INDEX = "https://www.sec.gov/Archives/edgar/daily-index/"
INSIDER, FORMD = {"3", "3/A", "4", "4/A", "5", "5/A"}, {"D", "D/A"}
BATCH = 100
MAX_UNREADABLE = 0.02            # more than this share of a day unreadable: the format changed, so fail loudly


def index_rows(text: str) -> list[tuple[str, str]]:
    """[(accession, path)] of the wanted forms in one form.YYYYMMDD.idx; a filing is listed once per company or person on it."""
    out = {}
    for ln in text.splitlines():
        m = re.match(r"(\S+(?: \S+)*?)\s{2,}.*\s(edgar/data/\d+/([\d-]{20})\.txt)\s*$", ln)
        if m and m[1] in INSIDER | FORMD:
            out[m[3]] = m[2]
    return list(out.items())


def _t(e, path: str) -> str | None:
    """The text at a path; ownership fields wrap theirs in <value>."""
    x = e.find(path) if e is not None else None
    if x is None:
        return None
    v = x.find("value")
    return ((v if v is not None else x).text or "").strip() or None


def _day(v: str | None):
    return _d((v or "")[:10])


def quarter(d: dt.date) -> str:
    return f"{d.year}q{(d.month - 1) // 3 + 1}"


def parse(accession: str, text: str) -> dict | None:
    """The rows of one filing, in the shape of sec_bulk's tables. None when it has no XML."""
    m = re.search(r"<XML>\s*(.*?)\s*</XML>", text, re.S)
    filed = re.search(r"FILED AS OF DATE:\s*(\d{8})", text)
    form = re.search(r"CONFORMED SUBMISSION TYPE:\s*(\S+)", text)
    if not m or not filed or not form:
        return None
    filed = dt.datetime.strptime(filed[1], "%Y%m%d").date()
    root = ET.fromstring(m[1].encode())
    return (_formd if form[1] in FORMD else _insider)(accession, form[1], filed, root)


def _insider(acc, form, filed, r) -> dict:
    owners, trans = [], []
    for o in r.findall("reportingOwner"):
        rel = o.find("reportingOwnerRelationship")
        kinds = [k for tag, k in (("isDirector", "Director"), ("isOfficer", "Officer"), ("isTenPercentOwner", "TenPercentOwner"), ("isOther", "Other"))
                 if (_t(rel, tag) or "").lower() in ("1", "true")]
        name = _t(o, "reportingOwnerId/rptOwnerName")
        owners.append((acc, _s(_t(o, "reportingOwnerId/rptOwnerCik"), 20), _s(name), owner_name_norm(name or ""), _s(",".join(kinds), 200),
                       _s(_t(rel, "officerTitle"), 300), _s(_t(o, "reportingOwnerAddress/rptOwnerCity"), 100),
                       _s(_t(o, "reportingOwnerAddress/rptOwnerState"), 10)))
    for i, t in enumerate(r.findall("nonDerivativeTable/nonDerivativeTransaction"), 1):
        trans.append((acc, i, _s(_t(t, "securityTitle"), 300), _day(_t(t, "transactionDate")), _s(_t(t, "transactionCoding/transactionCode"), 5),
                      _n(_t(t, "transactionAmounts/transactionShares")), _n(_t(t, "transactionAmounts/transactionPricePerShare")),
                      _s(_t(t, "transactionAmounts/transactionAcquiredDisposedCode"), 2),
                      _n(_t(t, "postTransactionAmounts/sharesOwnedFollowingTransaction")), _s(_t(t, "ownershipNature/directOrIndirectOwnership"), 2)))
    return {"sec_insider_filings": [(acc, quarter(filed), filed, _day(_t(r, "periodOfReport")), _s(form, 20), _s(_t(r, "issuer/issuerCik"), 20),
                                     _s(_t(r, "issuer/issuerName")), _s(_t(r, "issuer/issuerTradingSymbol"), 20))],
            "sec_insider_owners": owners, "sec_insider_trans": trans}


def _formd(acc, form, filed, r) -> dict:
    i, o = r.find("primaryIssuer"), r.find("offeringData")
    target = _t(o, "offeringSalesAmounts/totalOfferingAmount") or ""
    items = [x.text.strip() for x in o.findall("federalExemptionsExclusions/item") if x.text]
    row = (acc, quarter(filed), filed, _s(form, 10), _s(_t(i, "cik"), 20), _s(_t(i, "entityName")), _s(_t(i, "entityType"), 100),
           _s(_t(i, "issuerAddress/street1")), _s(_t(i, "issuerAddress/city"), 100), _s(_t(i, "issuerAddress/stateOrCountry"), 10),
           _s(_t(i, "issuerAddress/zipCode"), 20), _s(_t(i, "jurisdictionOfInc"), 100), _s(_t(o, "industryGroup/industryGroupType"), 100),
           _s(_t(o, "industryGroup/investmentFundInfo/investmentFundType"), 100), _s(", ".join(items), 200),
           _t(o, "typeOfFiling/newOrAmendment/isAmendment") == "true", _s(_t(o, "typeOfFiling/newOrAmendment/previousAccessionNumber"), 30),
           _day(_t(o, "typeOfFiling/dateOfFirstSale")), _n(_t(o, "minimumInvestmentAccepted")), _n(target),
           _n(_t(o, "offeringSalesAmounts/totalAmountSold")), _n(_t(o, "investors/totalNumberAlreadyInvested")), _s(_t(o, "issuerSize/revenueRange"), 50),
           _s(_t(o, "issuerSize/aggregateNetAssetValueRange"), 50), target.lower().startswith("indefinite"))
    people = []
    for n, p in enumerate(r.findall("relatedPersonsList/relatedPersonInfo"), 1):
        name = " ".join(x for x in (_t(p, f"relatedPersonName/{k}") for k in ("firstName", "middleName", "lastName")) if x)
        rels = [x.text.strip() for x in p.findall("relatedPersonRelationshipList/relationship") if x.text]
        people.append((acc, n, _s(name), normalize_name(name), _s(", ".join(rels), 200), _s(_t(p, "relationshipClarification"), 300),
                       _s(_t(p, "relatedPersonAddress/city"), 100), _s(_t(p, "relatedPersonAddress/stateOrCountry"), 10)))
    return {"sec_formd": [row], "sec_formd_people": people}


COLS = {
    "sec_insider_filings": ["accession", "quarter", "filing_date", "period", "form", "issuer_cik", "issuer_name", "ticker"],
    "sec_insider_owners": ["accession", "owner_cik", "owner_name", "name_norm", "relationship", "title", "city", "state"],
    "sec_insider_trans": ["accession", "sk", "security_title", "trans_date", "code", "shares", "price", "acq_disp", "shares_after", "direct_indirect"],
    "sec_formd": ["accession", "quarter", "filing_date", "form", "cik", "issuer_name", "entity_type", "street", "city", "state", "zip", "jurisdiction",
                  "industry", "fund_type", "exemptions", "is_amendment", "previous_accession", "sale_date", "min_investment", "offering_amount",
                  "amount_sold", "investors", "revenue_range", "nav_range", "offering_indefinite"],
    "sec_formd_people": ["accession", "seq", "name", "name_norm", "relationships", "clarification", "city", "state"],
}


def store(conn, filings: list[tuple[str, dict]]) -> None:
    accs = [a for a, _ in filings]
    for t in reversed(COLS):
        conn.execute(f"DELETE FROM {t} WHERE accession = ANY(%s)", (accs,))
    with conn.cursor() as cur:
        for t, cols in COLS.items():
            db.copy_rows(cur, t, cols, (r for _, f in filings for r in f.get(t, ())))
    conn.commit()


def days_due(today: dt.date | None = None) -> list[tuple[str, str]]:
    """[(yyyymmdd, index url)] of the finished days after the newest quarterly set that aren't loaded yet, oldest first."""
    today = today or dt.date.today()
    with db.connect() as conn:
        q = conn.execute("SELECT min(m) FROM (SELECT max(quarter) AS m FROM sec_runs WHERE dataset IN ('form345', 'formd') GROUP BY dataset) x").fetchone()[0]
        done = {r[0] for r in conn.execute("SELECT quarter FROM sec_runs WHERE dataset = 'edgar-day'").fetchall()}
    y, n = int(q[:4]), int(q[5])
    out = []
    while True:
        y, n = (y + 1, 1) if n == 4 else (y, n + 1)
        if (y, n) > (today.year, (today.month - 1) // 3 + 1):
            return out
        r = fetch.get(f"{INDEX}{y}/QTR{n}/index.json", timeout=60)
        if r.status_code in (403, 404):            # the quarter's folder appears with its first filing day
            continue
        r.raise_for_status()
        for it in r.json()["directory"]["item"]:
            m = re.fullmatch(r"form\.(\d{8})\.idx", it["name"])
            if m and m[1] not in done and m[1] < today.strftime("%Y%m%d"):
                out.append((m[1], f"{INDEX}{y}/QTR{n}/{it['name']}"))


def load_day(day: str, url: str, status=print) -> int:
    t0 = time.time()
    r = fetch.get(url, timeout=120)
    r.raise_for_status()
    rows = index_rows(r.text)
    if not rows:
        raise RuntimeError(f"{url}: no Form 3, 4, 5 or D lines found")
    with db.connect() as conn:
        accs = [a for a, _ in rows]
        held = {x[0] for x in conn.execute("SELECT accession FROM sec_insider_filings WHERE accession = ANY(%s) UNION ALL "
                                           "SELECT accession FROM sec_formd WHERE accession = ANY(%s)", (accs, accs)).fetchall()}
        conn.commit()
        batch, new, bad = [], 0, []
        for acc, path in rows:
            if acc in held:
                continue
            r = fetch.get("https://www.sec.gov/Archives/" + path, timeout=120)
            if r.status_code != 404:               # 404: the SEC took the filing down
                r.raise_for_status()
            try:
                f = parse(acc, r.text) if r.status_code == 200 else None
            except (ET.ParseError, AttributeError) as e:
                status(f"sec daily {day}: {acc} unreadable ({type(e).__name__})")
                f = None
            if f is None:
                bad.append(acc)
                continue
            batch.append((acc, f))
            new += 1
            if len(batch) >= BATCH:
                store(conn, batch)
                batch = []
        if batch:
            store(conn, batch)
        if len(bad) > max(3, MAX_UNREADABLE * len(rows)):
            raise RuntimeError(f"sec daily {day}: {len(bad)} of {len(rows)} filings could not be read, first {bad[0]}")
        conn.execute("INSERT INTO sec_runs (dataset, quarter, rows) VALUES ('edgar-day', %s, %s)", (day, len(rows)))
        conn.commit()
    status(f"sec daily {day}: {new:,} new of {len(rows):,} filings" + (f", {len(bad)} unreadable" if bad else "") + f" ({time.time() - t0:.0f}s)")
    return new


def load(status=print) -> int:
    return sum(load_day(d, u, status) for d, u in days_due())


def derived(status=print) -> None:
    """What sec_bulk.refresh builds after a new quarter. Fund order by its rules only (no model calls: names it can't place wait for the
    quarterly run)."""
    from app import corporate
    from loader import buybacks, formd_order, formd_parties, sec_bulk
    for name, fn in (("form d parties", lambda: formd_parties.build(status)), ("links, sales and offerings", lambda: corporate.build(status, offerings=True)),
                     ("fund order", lambda: formd_order.build(status, haiku_families=0)), ("sales against buybacks", lambda: buybacks.sales(status)),
                     ("boards", lambda: sec_bulk.boards(status))):
        t0 = time.time()
        fn()
        status(f"sec daily: {name} ({time.time() - t0:.0f}s)")


def main() -> int:
    lock = db.only_one("sec_daily")
    if lock is None:
        print("sec daily: already running")
        return 9
    new = load()
    if not new:
        print("sec daily: nothing new")
        return 9                     # nothing new: not a failure (scripts/nightly.sh)
    if "load" not in sys.argv[1:]:
        derived()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
