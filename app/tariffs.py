"""Tariff pages (loader/tariff.py, owner 2026-12-22): /tariffs, /tariffs/rates, /tariffs/code/<digits>, /tariffs/imports,
/tariffs/special, /tariffs/exclusions, /tariffs/company/<key>, /tariffs/rulings. Every figure carries its source and date."""
from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()

KIND_LABEL = {"formd": "Form D private offerings", "sec": "SEC filer", "adv": "Investment adviser", "fed": "Federal awards",
              "contractor": "Nonprofit contractor", "lda_client": "Lobbying client", "org": "Nonprofit", "pat_assignee": "Patents",
              "ipo_company": "IPO registration", "fec_committee": "Political committee (FEC)", "fara_registrant": "Foreign agents (FARA)",
              "f5500": "Retirement and benefit plans (Form 5500)"}


def company_url(key: str) -> str:
    return "/tariffs/company/" + quote(key, safe="")


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, company_url=company_url, **ctx)


def _loads(conn) -> dict:
    if not conn.execute("SELECT to_regclass('tariff.loads') IS NOT NULL AS t").fetchone()["t"]:
        raise HTTPException(404)
    return {r["name"]: r for r in conn.execute("SELECT * FROM tariff.loads").fetchall()}


def _latest_import(loads: dict):
    months = [r["as_of"] for n, r in loads.items() if n.startswith("imports_")]
    return (min(months), max(months), len(months)) if months else (None, None, 0)


def _fmt(code: str) -> str:
    """0101210010 -> 0101.21.00.10"""
    parts = [code[:4], code[4:6], code[6:8], code[8:10]]
    return ".".join(p for p in parts if p)


@router.get("/tariffs", response_class=HTMLResponse)
def overview(request: Request):
    with db.conn() as conn:
        loads = _loads(conn)
        first, last, n_months = _latest_import(loads)
        t = conn.execute("""SELECT (SELECT count(*) FROM tariff.hts WHERE length(code) >= 8) AS lines,
                                   (SELECT count(DISTINCT year) FROM tariff.rates) AS years,
                                   (SELECT count(*) FROM tariff.actions) AS actions,
                                   (SELECT count(*) FROM tariff.exclusions WHERE kind = 'request') AS requests,
                                   (SELECT count(*) FROM tariff.companies) AS companies""").fetchone()
        recent = conn.execute("""SELECT month, sum(gen_val) AS value, sum(con_val) AS consumption, sum(duty) AS duty FROM tariff.month_totals
                                 GROUP BY month ORDER BY month DESC LIMIT 13""").fetchall()
    return _render(request, "tariffs.html", loads=loads, totals=t, first=first, last=last, n_months=n_months, recent=recent)


@router.get("/tariffs/rates", response_class=HTMLResponse)
def rates(request: Request, q: str = Query("", max_length=120)):
    q = q.strip()
    with db.conn() as conn:
        loads = _loads(conn)
        rows = []
        if q:
            d = re.sub(r"[.\s]", "", q)
            if d.isdigit() and len(d) >= 2:
                rows = conn.execute("""SELECT code, htsno, path, general, special, column2 FROM tariff.hts WHERE code LIKE %s
                                       ORDER BY seq LIMIT 300""", (d + "%",)).fetchall()
            else:
                rows = conn.execute("""SELECT code, htsno, path, general, special, column2 FROM tariff.hts
                                       WHERE code IS NOT NULL AND to_tsvector('english', coalesce(path, '')) @@ websearch_to_tsquery('english', %s)
                                       ORDER BY (length(code) >= 8) DESC, seq LIMIT 200""", (q,)).fetchall()
        chapters = [] if q else conn.execute("""SELECT left(code, 2) AS chapter, min(path) FILTER (WHERE length(code) = 4) AS example, count(*) AS n
                                                FROM tariff.hts WHERE code IS NOT NULL GROUP BY 1 ORDER BY 1""").fetchall()
    return _render(request, "tariff_rates.html", loads=loads, q=q, rows=rows, chapters=chapters)


@router.get("/tariffs/code/{code}", response_class=HTMLResponse)
def code_page(request: Request, code: str):
    code = re.sub(r"\D", "", code)
    if not 4 <= len(code) <= 10:
        raise HTTPException(404)
    hts8 = code[:8]
    with db.conn() as conn:
        loads = _loads(conn)
        line = conn.execute("SELECT * FROM tariff.hts WHERE code = %s ORDER BY seq LIMIT 1", (code,)).fetchone()
        children = conn.execute("""SELECT code, htsno, description, general FROM tariff.hts WHERE code LIKE %s AND code <> %s
                                   ORDER BY seq LIMIT 200""", (code + "%", code)).fetchall()
        # the rate is set at the 8-digit line; a 10-digit statistical line takes it from there
        rate_line = line if line and line["general"] else conn.execute(
            "SELECT * FROM tariff.hts WHERE code = %s ORDER BY seq LIMIT 1", (hts8,)).fetchone()
        special = []
        notes = (line or {}).get("ch99") or (rate_line or {}).get("ch99") or []
        if notes:
            special = conn.execute("SELECT htsno, path, general FROM tariff.hts WHERE htsno = ANY(%s) ORDER BY htsno", (list(notes),)).fetchall()
        listed = []
        if conn.execute("SELECT to_regclass('tariff.ch99_notes') IS NOT NULL AS t").fetchone()["t"]:
            listed = conn.execute("""SELECT note, sub, headings, intro, code FROM tariff.ch99_notes WHERE code = ANY(%s)
                                     ORDER BY note::int, headings[1] LIMIT 60""",
                                  ([code[:n] for n in (4, 6, 8, 10) if n <= len(code)],)).fetchall()
        history = conn.execute("SELECT year, general, special, column2 FROM tariff.rates WHERE hts8 = %s ORDER BY year DESC",
                               (hts8,)).fetchall() if len(code) >= 8 else []
        monthly = conn.execute("""SELECT month, sum(gen_val) AS value, sum(con_val) AS consumption, sum(duty) AS duty FROM tariff.imports
                                  WHERE hts10 LIKE %s GROUP BY month ORDER BY month DESC LIMIT 36""", (code + "%",)).fetchall()
        countries = []
        if monthly:
            latest = monthly[0]["month"]
            countries = conn.execute("""SELECT c.name, i.cty, sum(i.gen_val) AS value, sum(i.duty) AS duty, sum(i.con_val) AS consumption
                                        FROM tariff.imports i LEFT JOIN tariff.countries c USING (cty)
                                        WHERE i.hts10 LIKE %s AND i.month > (%s::date - interval '12 months') GROUP BY 1, 2
                                        ORDER BY 3 DESC NULLS LAST LIMIT 20""", (code + "%", latest)).fetchall()
        actions = conn.execute("""SELECT DISTINCT a.doc, a.program, a.title, a.published, a.url FROM tariff.action_codes c
                                  JOIN tariff.actions a USING (doc) WHERE c.code = ANY(%s) OR c.code LIKE %s
                                  ORDER BY a.published DESC LIMIT 40""",
                               ([code, hts8, code[:6]], code + "%")).fetchall()
        excl = conn.execute("""SELECT requester AS name, requester_key AS key, count(*) AS requests, count(*) FILTER (WHERE decision='granted') AS granted,
                                      count(*) FILTER (WHERE decision='denied') AS denied FROM tariff.exclusions
                               WHERE kind = 'request' AND hts10 LIKE %s AND requester_key IS NOT NULL GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 25""",
                            (code + "%",)).fetchall()
        comm = conn.execute("SELECT description, unit FROM tariff.commodities WHERE hts10 = %s", (code,)).fetchone()
    if not (line or monthly or history or comm):
        raise HTTPException(404)
    return _render(request, "tariff_code.html", loads=loads, code=code, label=_fmt(code), line=line, rate_line=rate_line, children=children,
                   special=special, listed=listed, history=history, monthly=monthly, countries=countries, actions=actions, excl=excl, comm=comm)


@router.get("/tariffs/imports", response_class=HTMLResponse)
def imports_page(request: Request, country: str = Query("", max_length=4), chapter: str = Query("", max_length=2)):
    country = country if country.isdigit() else ""
    chapter = chapter if chapter.isdigit() else ""
    where, args = [], []
    if country:
        where.append("cty = %s")
        args.append(country)
    if chapter:
        where.append("chapter = %s")
        args.append(chapter)
    w = ("WHERE " + " AND ".join(where)) if where else ""
    with db.conn() as conn:
        loads = _loads(conn)
        monthly = conn.execute(f"""SELECT month, sum(gen_val) AS value, sum(con_val) AS consumption, sum(dut_val) AS dutiable, sum(duty) AS duty
                                   FROM tariff.month_totals {w} GROUP BY month ORDER BY month DESC""", args).fetchall()
        since = None
        by_country, by_chapter = [], []
        if monthly:
            since = monthly[min(11, len(monthly) - 1)]["month"]
            w2 = (w + " AND " if w else "WHERE ") + "month >= %s"
            by_country = conn.execute(f"""SELECT m.cty, c.name, sum(gen_val) AS value, sum(duty) AS duty, sum(con_val) AS consumption
                                          FROM tariff.month_totals m LEFT JOIN tariff.countries c USING (cty) {w2} GROUP BY 1, 2
                                          ORDER BY 3 DESC NULLS LAST LIMIT 30""", args + [since]).fetchall()
            by_chapter = conn.execute(f"""SELECT chapter, sum(gen_val) AS value, sum(duty) AS duty, sum(con_val) AS consumption
                                          FROM tariff.month_totals {w2} GROUP BY 1 ORDER BY 2 DESC NULLS LAST LIMIT 30""", args + [since]).fetchall()
        countries = conn.execute("SELECT cty, name FROM tariff.countries ORDER BY name").fetchall()
    return _render(request, "tariff_imports.html", loads=loads, monthly=monthly, since=since, by_country=by_country, by_chapter=by_chapter,
                   countries=countries, country=country, chapter=chapter)


@router.get("/tariffs/special", response_class=HTMLResponse)
def special(request: Request, program: str = Query("", max_length=3), exclusions: int = 0):
    program = program if program in ("301", "232", "201") else ""
    with db.conn() as conn:
        loads = _loads(conn)
        actions = conn.execute("""SELECT a.doc, a.program, a.title, a.type, a.published, a.url, a.exclusion,
                                         (SELECT count(*) FROM tariff.action_codes c WHERE c.doc = a.doc) AS codes
                                  FROM tariff.actions a WHERE (%s = '' OR program = %s) AND (%s = 0 OR exclusion)
                                  ORDER BY published DESC LIMIT 300""", (program, program, exclusions)).fetchall()
        lines = conn.execute("""SELECT htsno, path, general,
                                       (SELECT count(*) FROM tariff.hts x WHERE x.ch99 @> ARRAY[h.htsno]) AS covered
                                FROM tariff.hts h WHERE htsno ~ '^99(03\\.(8|9)|03\\.7)' AND length(code) = 8 ORDER BY htsno""").fetchall()
    note_lists = []
    with db.conn() as conn:
        if conn.execute("SELECT to_regclass('tariff.ch99_notes') IS NOT NULL AS t").fetchone()["t"]:
            note_lists = conn.execute("""SELECT note, sub, headings[1] AS heading, array_length(headings, 1) AS n_headings,
                                                left(min(intro), 220) AS intro, count(DISTINCT code) AS codes
                                         FROM tariff.ch99_notes GROUP BY note, sub, headings ORDER BY note::int, 3, 2""").fetchall()
    return _render(request, "tariff_special.html", note_lists=note_lists, loads=loads, actions=actions, lines=lines, program=program, only_exclusions=exclusions)


@router.get("/tariffs/action/{doc}", response_class=HTMLResponse)
def action(request: Request, doc: str):
    with db.conn() as conn:
        loads = _loads(conn)
        a = conn.execute("SELECT * FROM tariff.actions WHERE doc = %s", (doc[:30],)).fetchone()
        if not a:
            raise HTTPException(404)
        codes = conn.execute("""SELECT c.code, (SELECT h.path FROM tariff.hts h WHERE h.code = c.code ORDER BY seq LIMIT 1) AS path
                                FROM tariff.action_codes c WHERE c.doc = %s ORDER BY c.code LIMIT 3000""", (a["doc"],)).fetchall()
    return _render(request, "tariff_action.html", loads=loads, a=a, codes=codes, fmt_code=_fmt)


SORTS = {"requests": "requests DESC", "granted": "granted DESC", "objections": "objections_filed DESC",
         "donations": "coalesce(pac_given,0) + coalesce(employee_given,0) DESC"}


@router.get("/tariffs/exclusions", response_class=HTMLResponse)
def exclusions(request: Request, q: str = Query("", max_length=100), sort: str = Query("requests", max_length=12)):
    sort = sort if sort in SORTS else "requests"
    q = q.strip()
    with db.conn() as conn:
        loads = _loads(conn)
        from loader.recalls import core
        c = core(q) or q.upper()
        rows = conn.execute(f"""SELECT * FROM tariff.companies WHERE (%s = '' OR key LIKE %s) ORDER BY {SORTS[sort]}, name LIMIT 200""",
                            (q, "%" + c.replace("%", "") + "%")).fetchall()
        t = conn.execute("""SELECT metal, count(*) AS requests, count(*) FILTER (WHERE decision='granted') AS granted,
                                   count(*) FILTER (WHERE decision='denied') AS denied FROM tariff.exclusions WHERE kind='request' GROUP BY 1 ORDER BY 1""").fetchall()
    return _render(request, "tariff_exclusions.html", loads=loads, rows=rows, q=q, sort=sort, totals=t)


@router.get("/tariffs/company/{key:path}", response_class=HTMLResponse)
def company(request: Request, key: str):
    with db.conn() as conn:
        loads = _loads(conn)
        co = conn.execute("SELECT * FROM tariff.companies WHERE key = %s", (key,)).fetchone()
        if not co:
            raise HTTPException(404)
        filings = conn.execute("""SELECT doc_id, docket, metal, decision, product_class, hts10, posted FROM tariff.exclusions
                                  WHERE kind='request' AND requester_key = %s ORDER BY posted DESC LIMIT 200""", (key,)).fetchall()
        objectors = conn.execute("""SELECT objector AS name, objector_key AS key, count(*) AS n FROM tariff.exclusions
                                    WHERE kind='objection' AND requester_key = %s AND objector_key IS NOT NULL GROUP BY 1,2 ORDER BY 3 DESC LIMIT 25""", (key,)).fetchall()
        targets = conn.execute("""SELECT requester AS name, requester_key AS key, count(*) AS n FROM tariff.exclusions
                                  WHERE kind='objection' AND objector_key = %s AND requester_key IS NOT NULL GROUP BY 1,2 ORDER BY 3 DESC LIMIT 25""", (key,)).fetchall()
        money = conn.execute("SELECT cycle, kind, amount, gifts FROM tariff.company_money WHERE key = %s ORDER BY cycle DESC, kind", (key,)).fetchall()
        links = conn.execute("SELECT dst_kind, dst_key, dst_name, how FROM tariff.company_links WHERE key = %s ORDER BY dst_kind, dst_name", (key,)).fetchall()
        formd = [r["dst_key"] for r in links if r["dst_kind"] == "formd"]
        sec = [r["dst_key"] for r in links if r["dst_kind"] in ("sec", "ipo_company")]
        people = []
        if formd:
            people = conn.execute("""SELECT p.name, max(array_to_string(p.relationships, ', ')) AS role, max(f.filing_date) AS filed
                                     FROM sec_formd f JOIN sec_formd_people p USING (accession) WHERE f.cik = ANY(%s)
                                     GROUP BY p.name ORDER BY 3 DESC LIMIT 25""", (formd,)).fetchall()
        insiders = []
        if sec:
            insiders = conn.execute("""SELECT o.owner_name AS name, o.owner_cik, max(coalesce(o.title, o.relationship)) AS role, max(f.filing_date) AS filed
                                       FROM sec_insider_filings f JOIN sec_insider_owners o USING (accession) WHERE f.issuer_cik = ANY(%s)
                                       GROUP BY 1,2 ORDER BY 4 DESC LIMIT 25""", (sec,)).fetchall()
        donors = conn.execute("""SELECT name, name_norm, zip5, sum(total) AS total, max(occupation) AS occupation FROM fec_donor_totals
                                 WHERE cycle >= 2018 AND employer = ANY(%s) GROUP BY 1,2,3 ORDER BY 4 DESC LIMIT 25""",
                              ([co["name"].upper(), key],)).fetchall() if co["employee_given"] else []
    from app import politics
    from app.xlinks import SOURCES
    linked = []
    for r in links:
        src = SOURCES.get(r["dst_kind"])
        if src:
            linked.append({"label": KIND_LABEL.get(r["dst_kind"], src[1]), "url": src[2](r["dst_key"]), "name": r["dst_name"], "how": r["how"]})
    return _render(request, "tariff_company.html", loads=loads, co=co, filings=filings, objectors=objectors, targets=targets, money=money,
                   linked=linked, people=people, insiders=insiders, donors=donors, donor_url=politics.donor_url, fmt_code=_fmt)


@router.get("/tariffs/rulings", response_class=HTMLResponse)
def rulings(request: Request):
    with db.conn() as conn:
        loads = _loads(conn)
    return _render(request, "tariff_rulings.html", loads=loads)


def search(q: str, limit: int = 6) -> list[dict]:
    """Hits for the main search: tariff codes by number or words, for app/otherdata.py."""
    q = (q or "").strip()
    d = re.sub(r"[.\s]", "", q)
    words = re.sub(r"(?i)\b(tariffs?|duty|duties|hts|harmonized|rates?|import(s|ed)?|on|of|for|the)\b", " ", q).strip()
    asked = words != q
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('tariff.hts') IS NOT NULL AS t").fetchone()["t"]:
            return []
        if d.isdigit() and 6 <= len(d) <= 10 and "." in q:
            rows = conn.execute("SELECT code, path, general FROM tariff.hts WHERE code LIKE %s ORDER BY seq LIMIT %s", (d + "%", limit)).fetchall()
        elif asked and len(words) >= 3:
            rows = conn.execute("""SELECT code, path, general FROM tariff.hts WHERE length(code) >= 8 AND general IS NOT NULL
                                   AND to_tsvector('english', coalesce(path, '')) @@ websearch_to_tsquery('english', %s) ORDER BY seq LIMIT %s""",
                                (words, limit)).fetchall()
        else:
            return []
    return [{"name": f"{_fmt(r['code'])}: {r['path'][-110:]}" + (f" ({r['general']})" if r["general"] else ""),
             "url": f"/tariffs/code/{r['code']}", "record": "Tariff line", "state": None, "exact": True} for r in rows]
