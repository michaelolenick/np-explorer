"""Every company that files with the SEC, findable by name, former name and ticker (owner, 2026-12-25).

Source: EDGAR's submissions.zip, which loader/s1.py already downloads weekly. Builds
  sec_filers         one row per company: names, former names, tickers, industry, place, and its latest filings
  sec_insider_names  one row per person or entity that files Forms 3, 4 and 5, with their latest company
A company is a filer with an industry code, a ticker, an operating or investment entity type, or one FURP already has
SEC records for. People who only file ownership forms are in sec_insider_names, not here.

  python -m loader.sec_filers [--workers 4] [--zip PATH]
"""
from __future__ import annotations

import argparse
import json
import re
import zipfile
from multiprocessing import Pool
from pathlib import Path

from loader import db

OWNERSHIP = {"3", "4", "5", "3/A", "4/A", "5/A", "144", "144/A"}
ANNUAL = {"10-K", "10-K/A", "10-KT", "10-K405", "10-KSB", "20-F", "20-F/A", "40-F", "10-Q", "10-Q/A"}
KEEP, KEEP_OWN = 25, 25
COLS = ["cik", "name", "former_names", "tickers", "exchanges", "sic", "sic_desc", "state_inc", "entity_type", "ein", "city", "state",
        "squash", "words", "n_filings", "first_filed", "last_filed", "last_annual", "filings", "insider_filings", "on_furp"]
DDL = """
DROP TABLE IF EXISTS sec_filers_new;
CREATE TABLE sec_filers_new (cik bigint NOT NULL, name text NOT NULL, former_names jsonb, tickers text[], exchanges text[], sic text,
  sic_desc text, state_inc text, entity_type text, ein text, city text, state text, squash text[], words text, n_filings int,
  first_filed date, last_filed date, last_annual date, filings jsonb, insider_filings jsonb, on_furp boolean, loaded timestamptz DEFAULT now());
"""
_SUFFIX = re.compile(r"\b(?:inc|incorporated|corp|corporation|co|company|ltd|limited|plc|llc|lp|the)\b")

_known: set[int] = set()
_zip = ""


def squash(name: str) -> str:
    """The name without case, punctuation, spaces and company endings: "Kindly MD, Inc." -> "kindlymd"."""
    s = re.sub(r"[^a-z0-9 ]+", " ", re.sub(r"\s*/[A-Za-z]{2,3}/?\s*$", "", name or "").lower().replace("&", " and ").replace("'", ""))
    return re.sub(r"\s+", "", _SUFFIX.sub(" ", s)) or re.sub(r"\s+", "", s)


def facts(d: dict, known: set[int]) -> dict | None:
    """A sec_filers row from one submissions JSON; None for a filer that is not a company."""
    cik = int(d.get("cik") or 0)
    tickers = [t.upper() for t in d.get("tickers") or [] if t]
    if not cik or not d.get("name") or not (d.get("sic") or tickers or d.get("entityType") in ("operating", "investment") or cik in known):
        return None
    f = (d.get("filings") or {}).get("recent") or {}
    rows = list(zip(f.get("form") or [], f.get("filingDate") or [], f.get("accessionNumber") or [], f.get("primaryDocument") or [], strict=False))
    older = (d.get("filings") or {}).get("files") or []
    former = [{"name": x["name"], "from": (x.get("from") or "")[:10], "to": (x.get("to") or "")[:10]} for x in d.get("formerNames") or [] if x.get("name")]
    addr = (d.get("addresses") or {}).get("business") or {}
    ein = re.sub(r"\D", "", str(d.get("ein") or ""))
    names = [d["name"], *(x["name"] for x in former)]
    dates = [r[1] for r in rows if r[1]]

    def pick(keep, n):
        return [{"form": a, "filed": b, "accession": c, "doc": e} for a, b, c, e in rows if keep(a)][:n]
    return {"cik": cik, "name": d["name"][:300], "former_names": json.dumps(former[:20]), "tickers": tickers,
            "exchanges": [x for x in d.get("exchanges") or [] if x], "sic": d.get("sic") or None, "sic_desc": d.get("sicDescription") or None,
            "state_inc": d.get("stateOfIncorporation") or None, "entity_type": d.get("entityType") or None,
            "ein": ein if len(ein) == 9 and ein.strip("0") else None, "city": addr.get("city") or None, "state": addr.get("stateOrCountry") or None,
            "squash": sorted({squash(n) for n in names} - {""}), "words": " ".join(re.sub(r"[^a-z0-9]+", " ", n.lower().replace("'", "")) for n in names),
            "n_filings": len(rows) + sum(int(x.get("filingCount") or 0) for x in older),
            "first_filed": min([*dates, *(x["filingFrom"] for x in older if x.get("filingFrom"))], default=None), "last_filed": max(dates, default=None),
            "last_annual": max((r[1] for r in rows if r[0] in ANNUAL), default=None),
            "filings": json.dumps(pick(lambda a: a not in OWNERSHIP, KEEP)), "insider_filings": json.dumps(pick(lambda a: a in OWNERSHIP, KEEP_OWN)),
            "on_furp": cik in known}


def _init(z, known):
    global _zip, _known
    _zip, _known = z, known


def _part(a):
    k, n = a
    out = []
    with zipfile.ZipFile(_zip) as z:
        for x in [m for m in z.namelist() if re.fullmatch(r"CIK\d{10}\.json", m)][k::n]:
            try:
                row = facts(json.loads(z.read(x)), _known)
            except (ValueError, KeyError, TypeError):
                continue
            if row:
                out.append([row[c].replace("\\u0000", "").replace("\x00", "") if isinstance(row[c], str) else row[c] for c in COLS])
    return out


def build(z: Path, workers: int = 4, status=print) -> dict:
    with db.connect() as conn:
        known = {int(r[0]) for r in conn.execute("""
            SELECT DISTINCT issuer_cik FROM sec_insider_filings WHERE issuer_cik ~ '^\\d+$' UNION SELECT DISTINCT cik::text FROM sec_fin_subs
            UNION SELECT DISTINCT cik::text FROM sec_buybacks UNION SELECT DISTINCT cik::text FROM sec_exec_pay
            UNION SELECT DISTINCT cik::text FROM ipo_companies""").fetchall() if r[0] and str(r[0]).isdigit()}
        conn.execute(DDL)
        conn.commit()
        n, parts = 0, workers * 40
        with Pool(workers, _init, (str(z), known)) as pool, conn.cursor() as cur:
            for i, rows in enumerate(pool.imap_unordered(_part, [(k, parts) for k in range(parts)])):
                n += db.copy_rows(cur, "sec_filers_new", COLS, rows)
                if i % 20 == 19:
                    status(f"sec filers: {n:,} companies, {i + 1}/{parts}")
        if n < 50000:
            raise SystemExit(f"sec filers: only {n:,} companies read; the old table stays")
        old = conn.execute("SELECT to_regclass('sec_filers')").fetchone()[0]
        conn.execute("""CREATE UNIQUE INDEX ON sec_filers_new (cik); CREATE INDEX ON sec_filers_new USING gin (tickers);
                        CREATE INDEX ON sec_filers_new USING gin (squash); CREATE INDEX ON sec_filers_new USING gin (to_tsvector('simple', words));
                        DROP TABLE IF EXISTS sec_insider_names_new;
                        CREATE TABLE sec_insider_names_new AS
                          SELECT o.owner_cik, (array_agg(o.owner_name ORDER BY f.filing_date DESC))[1] AS name, count(DISTINCT o.accession)::int AS n_filings,
                                 count(DISTINCT f.issuer_cik)::int AS n_companies, max(f.filing_date) AS last_filed,
                                 (array_agg(f.issuer_cik ORDER BY f.filing_date DESC))[1] AS last_company_cik,
                                 (array_agg(f.issuer_name ORDER BY f.filing_date DESC))[1] AS last_company,
                                 (array_agg(coalesce(nullif(o.title, ''), o.relationship) ORDER BY f.filing_date DESC))[1] AS last_role
                          FROM sec_insider_owners o JOIN sec_insider_filings f USING (accession) WHERE o.owner_cik IS NOT NULL GROUP BY 1;
                        CREATE UNIQUE INDEX ON sec_insider_names_new (owner_cik);
                        CREATE INDEX ON sec_insider_names_new USING gin (to_tsvector('simple', name));
                        ANALYZE sec_filers_new; ANALYZE sec_insider_names_new;""")
        conn.execute("""DROP TABLE IF EXISTS sec_filers; ALTER TABLE sec_filers_new RENAME TO sec_filers;
                        DROP TABLE IF EXISTS sec_insider_names; ALTER TABLE sec_insider_names_new RENAME TO sec_insider_names;""")
        r = conn.execute("""SELECT count(*), count(*) FILTER (WHERE NOT on_furp), count(*) FILTER (WHERE NOT on_furp AND tickers <> '{}'),
                              count(*) FILTER (WHERE NOT on_furp AND last_annual > now() - interval '18 months'),
                              (SELECT count(*) FROM sec_insider_names) FROM sec_filers""").fetchone()
        conn.commit()
    res = dict(zip(("companies", "were_missing", "missing_with_ticker", "missing_filing_reports_now", "insiders"), r, strict=True), first_build=old is None)
    status(f"sec filers: {res}")
    return res


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", default=None)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    from loader import s1
    build(Path(a.zip) if a.zip else s1.RAW / "submissions.zip", a.workers)
