"""SEC companies, insiders and donors for assistants (owner, 2026-12-25): found by name, former name, ticker or CIK, with the
company's insiders, filings and selling stockholders. Used by app/public_api.py (search, search_dataset), app/mcp.py
(get_entity) and app/ask.py ("who are the insiders of ..."). Tables: loader/sec_filers.py, sec_bulk.py, sellers.py, fec.py.
"""
from __future__ import annotations

import re
from urllib.parse import quote, unquote

from app import db, slugs, suppress
from app.fmt import money
from app.config import SITE_URL
from app.names import normalize_name, query_tokens
from loader.sec_filers import squash

EDGAR = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={}"
SHARED_NAME = "Matched on the name only: a shared name is not proof of the same person."


def _url(path: str) -> str:
    return SITE_URL + path


def company_url(cik, name: str) -> str:
    return _url(slugs.canonical("company", str(int(cik)), name))


def insider_url(cik, name: str) -> str:
    return _url(slugs.canonical("insider", str(int(cik)), name))


def seller_url(name_norm: str) -> str:
    return _url("/sellers/holder?key=" + quote(name_norm))


def _day(d) -> str | None:
    return str(d)[:10] if d else None


def _ready(conn) -> bool:
    return conn.execute("SELECT to_regclass('sec_filers') AS t").fetchone()["t"] is not None


def _filings(cik, rows) -> list[dict]:
    return [{"form": f["form"], "filed": f["filed"], "original_url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
             f"{f['accession'].replace('-', '')}/{f.get('doc') or f['accession'] + '-index.htm'}"} for f in rows or []]


# --- companies -------------------------------------------------------------------------------------------------------

def filer(cik) -> dict | None:
    """The sec_filers row of one CIK, for the company page and the tools."""
    with db.conn() as conn:
        return conn.execute("SELECT * FROM sec_filers WHERE cik = %s", (int(cik),)).fetchone() if _ready(conn) else None


def companies(q: str, limit: int = 10) -> list[dict]:
    """sec_filers rows for a ticker, CIK, name or former name, best first."""
    q = (q or "").strip()
    sq = squash(q)
    words = [w for w in query_tokens(q) if squash(w)] or query_tokens(q)
    ticker = q.lstrip("$").upper() if re.fullmatch(r"\$?[A-Za-z]{1,5}(?:[.-][A-Za-z]{1,2})?", q) else None
    cik = int(m[1]) if (m := re.fullmatch(r"(?:CIK\s*)?0*(\d{3,10})", q, re.I)) else None
    if not sq and not cik:
        return []
    from app import queries
    with db.conn() as conn:
        if not _ready(conn):
            return []
        conn.execute("SET LOCAL statement_timeout = '6s'")
        return conn.execute("""
            WITH c AS (SELECT cik FROM sec_filers WHERE cik = %(cik)s
                       UNION SELECT cik FROM sec_filers WHERE tickers @> ARRAY[%(ticker)s]::text[]
                       UNION SELECT cik FROM sec_filers WHERE squash @> ARRAY[%(sq)s]::text[]
                       UNION (SELECT cik FROM sec_filers WHERE to_tsvector('simple', words) @@ to_tsquery('simple', %(ts)s) LIMIT 3000))
            SELECT f.*, (f.cik = %(cik)s) IS TRUE AS by_cik, (f.tickers @> ARRAY[%(ticker)s]::text[]) IS TRUE AS by_ticker,
                   f.squash @> ARRAY[%(sq)s]::text[] AS by_name
            FROM c JOIN sec_filers f USING (cik)
            ORDER BY (f.cik = %(cik)s) IS TRUE DESC, (f.tickers @> ARRAY[%(ticker)s]::text[]) IS TRUE DESC, f.squash @> ARRAY[%(sq)s]::text[] DESC,
                     (f.tickers <> '{}') DESC, (f.last_annual > current_date - 550) IS TRUE DESC, f.n_filings DESC, f.cik LIMIT %(n)s""",
                            {"cik": cik, "ticker": ticker, "sq": sq, "ts": queries._tsq(words, True) or "zzzz", "n": limit}).fetchall()


def insiders_of(cik, limit: int = 40) -> list[dict]:
    """Officers, directors and 10% owners who filed Forms 3, 4 or 5 for the company, latest first."""
    with db.conn() as conn:
        rows = conn.execute("""
            SELECT o.owner_cik, (array_agg(o.owner_name ORDER BY f.filing_date DESC))[1] AS name,
                   string_agg(DISTINCT o.relationship, ', ') AS roles, (array_agg(nullif(o.title, '') ORDER BY f.filing_date DESC)
                     FILTER (WHERE nullif(o.title, '') IS NOT NULL))[1] AS title, min(f.filing_date) AS first, max(f.filing_date) AS last
            FROM sec_insider_filings f JOIN sec_insider_owners o USING (accession) WHERE f.issuer_cik = %s AND o.owner_cik IS NOT NULL
            GROUP BY 1 ORDER BY max(f.filing_date) DESC, 2 LIMIT %s""", (str(int(cik)).zfill(10), limit)).fetchall()
    return [{"name": r["name"], "title": r["title"], "roles": ", ".join(dict.fromkeys((r["roles"] or "").replace("TenPercentOwner", "10% owner").split(","))),
             "first_filed": _day(r["first"]), "last_filed": _day(r["last"]), "insider_cik": str(int(r["owner_cik"])), "kind": "sec_insider",
             "key": str(int(r["owner_cik"])), "url": insider_url(r["owner_cik"], r["name"])}
            for r in rows if not suppress.is_suppressed_name(r["name"])]


def company(row: dict, full: bool = True) -> dict:
    """One company as the tools return it; full adds its insiders and filings."""
    cik = str(row["cik"])
    out = {"name": row["name"], "kind": "sec", "key": cik, "cik": cik, "tickers": row["tickers"] or [],
           "former_names": [f"{x['name']} (until {x['to']})" for x in row["former_names"] or []], "industry": row["sic_desc"],
           "city": row["city"], "state": row["state"], "last_filed": _day(row["last_filed"]), "url": company_url(cik, row["name"])}
    if not full:
        return out
    with db.conn() as conn:
        sell = conn.execute("SELECT 1 FROM sellers.holders WHERE cik = %s LIMIT 1", (int(cik),)).fetchone()
    return out | {"insiders": insiders_of(cik), "filings": _filings(cik, row["filings"][:15]),
                  "latest_insider_filings": _filings(cik, row["insider_filings"][:10]),
                  "selling_stockholders_url": _url(f"/sellers/issuer/{cik}") if sell else None, "original_url": EDGAR.format(cik)}


# --- insiders and selling stockholders -------------------------------------------------------------------------------

def insiders(q: str, limit: int = 10) -> list[dict]:
    """People and entities who file Forms 3, 4 and 5, by name in any order."""
    words = query_tokens(q)
    if not words or suppress.is_suppressed_name(q):
        return []
    from app import queries
    with db.conn() as conn:
        if not _ready(conn):
            return []
        conn.execute("SET LOCAL statement_timeout = '6s'")
        rows = conn.execute("""SELECT * FROM sec_insider_names WHERE to_tsvector('simple', name) @@ to_tsquery('simple', %s)
                               ORDER BY to_tsvector('simple', name) @@ to_tsquery('simple', %s) DESC, last_filed DESC, n_filings DESC LIMIT %s""",
                            (queries._tsq(words, True), queries._tsq(words, False), limit)).fetchall()
    return [{"name": r["name"], "latest_role": r["last_role"], "latest_company": r["last_company"],
             "latest_company_url": company_url(r["last_company_cik"], r["last_company"]), "last_filed": _day(r["last_filed"]),
             "kind": "sec_insider", "key": str(int(r["owner_cik"])), "url": insider_url(r["owner_cik"], r["name"])}
            for r in rows if not suppress.is_suppressed_name(r["name"])]


def sellers(q: str, limit: int = 10) -> list[dict]:
    """Stockholders named in resale registration statements, one row per name and company, with the latest filing."""
    words = query_tokens(q)
    if not words or suppress.is_suppressed_name(q):
        return []
    with db.conn() as conn:
        if conn.execute("SELECT to_regclass('sellers.holders') AS t").fetchone()["t"] is None:
            return []
        conn.execute("SET LOCAL statement_timeout = '6s'")
        rows = conn.execute("""SELECT * FROM (SELECT DISTINCT ON (name_norm, cik) name_norm, name_raw, cik, issuer, form, filed, shares_offered, url
                                 FROM (SELECT * FROM sellers.holders WHERE to_tsvector('simple', name_norm) @@ plainto_tsquery('simple', %s) LIMIT 2000) h
                                 ORDER BY name_norm, cik, filed DESC) x ORDER BY filed DESC LIMIT %s""", (" ".join(words).upper(), limit)).fetchall()
    return [{"name": r["name_raw"], "company": r["issuer"], "company_url": company_url(r["cik"], r["issuer"]), "company_cik": str(r["cik"]),
             "shares_offered": f"{r['shares_offered']:,.0f}" if r["shares_offered"] else None, "form": r["form"], "filed": _day(r["filed"]),
             "url": seller_url(r["name_norm"]), "original_url": r["url"]} for r in rows if not suppress.is_suppressed_name(r["name_raw"])]


def dataset(q: str, limit: int = 10) -> dict:
    """search_dataset("insider-trades"): companies (the two best in full when the name, ticker or CIK is theirs),
    then insiders and selling stockholders with that name."""
    found = companies(q, limit)
    return {"companies": [company(c, full=i < 2 and bool(c["by_cik"] or c["by_ticker"] or c["by_name"])) for i, c in enumerate(found)], "insiders": insiders(q, limit), "selling_stockholders": sellers(q, limit)}


def same_name_donors(name: str, limit: int = 10) -> list[dict]:
    """FEC donors with an insider's name ("Bailey David F": the surname comes first), largest first. The employer tells who is who."""
    from app import politics
    words = [w for w in re.sub(r"[^a-z ]+", " ", name.lower().replace("'", "")).split() if w not in ("jr", "sr", "ii", "iii", "iv")]
    if not politics.PUBLIC or not 2 <= len(words) <= 4:
        return []
    last, first = words[0], words[1:]
    names = {f"{first[0]} {last}", " ".join([*first, last]), f"{first[-1]} {last}"} if len(first) > 1 else {f"{first[0]} {last}"}
    rows = [d for n in sorted(names) for d in politics.search_donors(n, limit=limit)]
    return [{"name": d["name"], "employer": d["employer"], "city": d["city"], "state": d["state"], "total": money(d["total"]) if d["total"] else None,
             "kind": "fec_donor", "key": donor_key(d["name_norm"], d["zip5"]), "url": _url(politics.donor_url(d["name_norm"], d["zip5"])), "note": SHARED_NAME}
            for d in sorted(rows, key=lambda d: -(d["total"] or 0))[:limit]]


def entity(kind: str, key: str) -> dict | None:
    """get_entity for a company (sec) or an insider (sec_insider), by CIK or furp.org URL."""
    cik = slugs.parse("company" if kind == "sec" else "insider", unquote(str(key)).rstrip("/").rsplit("/", 1)[-1])
    if not cik:
        return None
    if kind == "sec":
        row = filer(cik)
        return company(row) if row else None
    from app import corporate
    d = corporate.insider(cik.zfill(10))
    if not d or suppress.is_suppressed_name(d["owner_name"]):
        return None
    at: dict = {}
    for r in d["rows"]:
        at.setdefault(r["issuer_cik"], {"company": r["issuer_name"], "ticker": r["ticker"], "title": r["title"] or None, "relationship": r["relationship"],
                                        "last_filed": _day(r["filing_date"]), "url": company_url(r["issuer_cik"], r["issuer_name"])})
    return {"name": d["owner_name"], "kind": "sec_insider", "key": str(int(cik)), "url": insider_url(cik, d["owner_name"]), "companies": list(at.values()),
            "filings": [{"form": r["form"], "company": r["issuer_name"], "filed": _day(r["filing_date"]),
                         "original_url": corporate.filing_url(r["issuer_cik"], r["accession"])} for r in d["rows"][:25]],
            "profiles": [{"name": p["display_name"], "url": _url(slugs.canonical("person", p["id"], p["display_name"])), "note": SHARED_NAME} for p in d["people"]],
            "same_name_donors": same_name_donors(d["owner_name"])}


# --- the officers and insiders of a company, asked in plain English --------------------------------------------------

_ROLES = r"(?:officers?|directors?|insiders?|executives?|board(?: members| of directors)?|management|leadership|10% owners?|ten percent owners?)"
_ASKED = re.compile(rf"^\s*(?:who(?:'s| is| are| were)?|list|show(?: me)?|name|find|what are)\b.*?\b{_ROLES}\b(?:\s*(?:,|and|or|&)\s*(?:the\s+)?{_ROLES})*\s+"
                    rf"(?:of|at|for|in|on)\s+(?:the\s+board\s+of\s+)?(?P<org>.+?)\s*\??\s*$", re.I)
_OF = re.compile(rf"^\s*(?P<org>[^?]+?)(?:'s|’s)?\s+(?:(?:sec|corporate|company)\s+)?insiders?(?:\s+list)?\s*\??\s*$", re.I)
_SEC = re.compile(r"\s*,?\s*\b(?:(?:named|listed|shown|reported)\s+)?(?:in|from|on|per|according to|with)\s+(?:its\s+|the\s+|their\s+)?(?:sec|edgar|form[s]?\s+[345]\b.*|insider)\b.*$", re.I)


def asked(question: str) -> str | None:
    """The company in "who are the officers, directors and insiders of X (in SEC filings)", when X is an SEC company and the
    question is about SEC filings or insiders, or no nonprofit is meant. None: not that question."""
    q = " ".join((question or "").split())
    m = _ASKED.match(_SEC.sub("", q)) or (_OF.match(q) if not re.match(r"\s*(?:who|what|which|list|show|how|did|do|does|has|have|top|biggest|largest)\b", q, re.I) else None)
    if not m:
        return None
    org = re.sub(r"^the\s+", "", m["org"].strip(" ,.\"“”'"), flags=re.I)
    found = companies(org, 1) if org else []
    if not found:
        return None
    if re.search(r"\b(?:insiders?|sec|edgar|forms?\s+[345])\b", q, re.I):
        return org
    return org if (found[0]["by_name"] or found[0]["by_ticker"]) and found[0]["tickers"] and not _nonprofit(org) else None


def _nonprofit(name: str) -> bool:
    from app import org_rank
    return any(squash(o["name"]) == squash(name) for o in org_rank.search(name, 5))


def answer(name: str) -> dict:
    """What ask returns for it: the company, then one row per insider."""
    found = companies(name, 4)
    if not found:
        return {"kind": "none"}
    c = company(found[0])
    return {"kind": "sec_insiders", "company": {k: v for k, v in c.items() if k != "insiders"}, "rows": c["insiders"], "total": len(c["insiders"]),
            "others": [company(x, full=False) for x in found[1:] if x["by_name"] or x["by_ticker"]], "url": c["url"].removeprefix(SITE_URL)}


# --- donors ----------------------------------------------------------------------------------------------------------

def donor_key(name_norm: str, zip5: str | None) -> str:
    return f"{zip5 or '00000'}:{name_norm}"


def donors(key: str) -> list[dict]:
    """The donor records a key means: "78749:andrew yashchuk" (search gives it), the furp.org URL, or a full name (every ZIP)."""
    from app import politics
    k = unquote(str(key)).strip().rstrip("/")
    m = re.search(r"(?:^|/)(\d{5})[/:|]([A-Za-z][A-Za-z0-9 .,'-]*)$", k)
    if m:
        pairs = [(m[1], normalize_name(m[2].replace("-", " ")) if "," in m[2] else re.sub(r"[^a-z0-9]+", " ", m[2].lower()).strip())]
    elif re.search(r"\d", k):
        return []
    else:
        pairs = [(d["zip5"] or "00000", d["name_norm"]) for d in politics.search_donors(k, limit=10)]
    if not politics.PUBLIC:
        return []
    got = [politics.donor(z, n.replace(" ", "-")) for z, n in pairs if not suppress.is_suppressed_name(n)]
    return [d for d in got if d]


def donor_entity(d: dict) -> dict:
    """A donor with every contribution: date, committee, amount and the FEC record."""
    r0, path = d["rows"][0], "/politics/donor/"
    key = donor_key(d["name_norm"], d["zip5"])
    rows = [{"date": _day(r["tran_date"]), "committee": r["committee"] or r["cmte_id"], "amount": money(r["amount"]) if r["amount"] is not None else None,
             "employer": r["employer"], "occupation": r["occupation"], "memo": "memo entry, not added to the total" if r["memo_cd"] == "X" else None,
             "committee_url": _url(slugs.canonical("committee", r["cmte_id"], r["committee"])) if r["committee"] else None,
             "original_url": f"https://docquery.fec.gov/cgi-bin/fecimg/?{r['image_num']}" if r["image_num"] else None} for r in d["rows"][:100]]
    people = [{"name": p["display_name"], "url": _url(slugs.canonical("person", p["id"], p["display_name"])), "note": SHARED_NAME} for p in d["people"]]
    held = [s | {"note": SHARED_NAME} for s in sellers(d["name_norm"], 25) if normalize_name(s["name"]) == d["name_norm"]]
    in_sec = [i | {"note": SHARED_NAME} for i in insiders(d["name_norm"], 25) if set(d["name_norm"].split()) <= set(query_tokens(i["name"]))]
    return {"name": d["donor_name"], "kind": "fec_donor", "key": key, "url": _url(f"{path}{d['zip5'] or '00000'}/{d['name_norm'].replace(' ', '-')}"),
            "city": r0["city"], "state": r0["state"], "zip": d["zip5"], "total": money(d["total"]), "contributions": rows,
            "contribution_count": str(len(d["rows"])), "source": "FEC individual contributions", "profiles": people,
            "same_name_selling_stockholder": held, "same_name_sec_insider": in_sec}
