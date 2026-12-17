"""Form 5500 (loader/form5500.py): the /form5500 hub with a sponsor search, one page per plan sponsor (EIN) and one
per person named as a signer or preparer, each with its cross-links (app/xlinks.py). The sponsors also appear in
the business registry search and pages once loader/form5500.py supplement has run."""

from __future__ import annotations

import os
import re
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app import db

router = APIRouter()
PUBLIC = os.environ.get("FORM5500_PUBLIC", "1") == "1"
SOURCE = ("Form 5500 and 5500-SF annual returns of employee benefit plans, from the Department of Labor's EFAST2 bulk "
          "datasets (plan years 2009 on, updated monthly): the plan, its sponsor, size, finances (Schedules H and I) and "
          "service providers with their fees (Schedule C).")
EFAST = "https://www.efast.dol.gov/5500Search/"
DATASETS = "https://www.dol.gov/agencies/ebsa/about-ebsa/our-activities/public-disclosure/foia/form-5500-datasets"
# Schedule C service codes, from the Department of Labor's instructions for Form 5500 (Schedule C, line 2).
SERVICE_CODES = {
    10: "Accounting (including auditing)", 11: "Actuarial", 12: "Claims processing", 13: "Contract administrator",
    14: "Plan administrator", 15: "Recordkeeping and information management", 16: "Consulting (general)",
    17: "Consulting (pension)", 18: "Custodial (other than securities)", 19: "Custodial (securities)",
    20: "Trustee (individual)", 21: "Trustee (bank or trust company)", 22: "Insurance agents and brokers",
    23: "Insurance services", 24: "Trustee (discretionary)", 25: "Trustee (directed)",
    26: "Investment advisory (participants)", 27: "Investment advisory (plan)", 28: "Investment management",
    29: "Legal", 30: "Employee (plan)", 31: "Named fiduciary", 32: "Real estate brokerage", 33: "Securities brokerage",
    34: "Valuation (appraisals)", 35: "Employee (plan sponsor)", 36: "Copying and duplicating",
    37: "Participant loan processing", 38: "Participant communication", 40: "Foreign entity", 49: "Other services",
    50: "Direct payment from the plan", 51: "Investment management fees paid directly by plan",
    52: "Investment management fees paid indirectly by plan", 53: "Insurance brokerage commissions and fees",
    54: "Sales loads", 55: "Other commissions", 56: "Non-monetary compensation", 57: "Redemption fees",
    58: "Product termination fees", 59: "Shareholder servicing fees", 60: "Sub-transfer agency fees",
    61: "Finders' and placement fees"}


def service_labels(codes) -> str:
    """'15 28' -> 'Recordkeeping and information management; Investment management'."""
    out = []
    for c in re.findall(r"\d+", codes or ""):
        label = SERVICE_CODES.get(int(c))
        if label and label not in out:
            out.append(label)
    return "; ".join(out)
PEOPLE_KINDS = ("preparer", "admin_signer", "sponsor_signer", "dfe_signer")
ROLES = {"preparer": "Preparer", "admin_signer": "Signed as plan administrator", "sponsor_signer": "Signed for the plan sponsor",
         "dfe_signer": "Signed for the direct filing entity", "preparer_firm": "Preparer's firm", "trust": "Fiduciary trust",
         "trustee": "Trustee or custodian", "sponsor_dba": "Sponsor's DBA", "sponsor_care_of": "Sponsor's care-of name",
         "admin_care_of": "Administrator's care-of name", "last_sponsor": "Previously reported sponsor"}
_STATE = re.compile(r"^[A-Za-z]{2}$")


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render  # app.main includes this router, so import at call time
    return render(request, template, f5=sys.modules[__name__], **ctx)


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('form5500_sponsors') AS t").fetchone()["t"] is not None


def overview() -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        totals = conn.execute("""SELECT (SELECT count(*) FROM form5500_sponsors) AS sponsors,
                                        (SELECT sum(filings) FROM form5500_sponsors) AS filings,
                                        (SELECT min(first_year) FROM form5500_sponsors) AS first,
                                        (SELECT max(last_year) FROM form5500_sponsors) AS last,
                                        (SELECT max(loaded) FROM form5500_files) AS loaded""").fetchone()
        files = conn.execute("SELECT year, form, rows FROM form5500_files ORDER BY year DESC, form").fetchall()
        states = conn.execute("""SELECT state, count(*) AS n, sum(filings) AS filings FROM form5500_sponsors
                                 WHERE state IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 60""").fetchall()
    return {"totals": totals, "files": files, "states": states}


def search(q: str, state: str | None, limit: int = 100) -> list[dict]:
    from loader.recalls import core
    where, params = [], {"lim": limit}
    digits = re.sub(r"\D", "", q)
    if len(digits) == 9:
        where.append("s.ein = %(ein)s")
        params["ein"] = digits
    elif q:
        c = core(q)
        if len(c) < 3:
            return []
        where.append("s.name_core LIKE %(q)s")
        params["q"] = c + "%"
    if state:
        where.append("s.state = %(st)s")
        params["st"] = state
    if not where:
        return []
    with db.conn() as conn:
        if not _ok(conn):
            return []
        return conn.execute(f"""SELECT s.* FROM form5500_sponsors s WHERE {" AND ".join(where)}
                                ORDER BY s.filings DESC, s.name LIMIT %(lim)s""", params).fetchall()


def sponsor(ein: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        s = conn.execute("SELECT * FROM form5500_sponsors WHERE ein = %s", (ein,)).fetchone()
        if not s:
            return None
        detail = conn.execute("SELECT to_regclass('form5500_fin') IS NOT NULL AS t").fetchone()["t"]
        if detail:
            filings = conn.execute("""SELECT f.*, x.assets_eoy, x.expenses_total, x.admin_expenses, x.benefits_paid, i.participants
                                      FROM form5500_filings f LEFT JOIN form5500_fin x USING (ack_id)
                                      LEFT JOIN form5500_plan_info i USING (ack_id) WHERE f.sponsor_ein = %s
                                      ORDER BY f.plan_year DESC NULLS LAST, f.date_received DESC NULLS LAST, f.plan_num LIMIT 300""",
                                   (ein,)).fetchall()
            providers = conn.execute("""SELECT p.name, p.ein, max(p.state) AS state, string_agg(DISTINCT p.service_codes, ' ') AS codes,
                                               sum(p.direct_comp) FILTER (WHERE p.kind = 'paid') AS comp,
                                               count(DISTINCT p.ack_id) AS filings, min(p.year) AS y0, max(p.year) AS y1
                                        FROM form5500_providers p JOIN form5500_filings f USING (ack_id) WHERE f.sponsor_ein = %s
                                        GROUP BY p.name, p.ein ORDER BY comp DESC NULLS LAST, filings DESC, p.name LIMIT 100""",
                                     (ein,)).fetchall()
            sfin = conn.execute("SELECT * FROM form5500_sponsor_fin WHERE ein = %s", (ein,)).fetchone() \
                if conn.execute("SELECT to_regclass('form5500_sponsor_fin') IS NOT NULL AS t").fetchone()["t"] else None
        else:
            filings = conn.execute("""SELECT * FROM form5500_filings WHERE sponsor_ein = %s
                                      ORDER BY plan_year DESC NULLS LAST, date_received DESC NULLS LAST, plan_num LIMIT 300""", (ein,)).fetchall()
            providers, sfin = [], None
        names = conn.execute("""SELECT n.kind, n.name, n.name_norm, n.state, n.ein, count(*) AS n, min(f.plan_year) AS y0, max(f.plan_year) AS y1
                                FROM form5500_names n JOIN form5500_filings f ON f.ack_id = n.ack_id
                                WHERE f.sponsor_ein = %s GROUP BY 1, 2, 3, 4, 5 ORDER BY 1, 2 LIMIT 300""", (ein,)).fetchall()
        biz = conn.execute("SELECT state, entity_id FROM biz_entities WHERE ein = %s AND source = 'form5500' LIMIT 1", (ein,)).fetchone() \
            if conn.execute("SELECT to_regclass('biz_entities') AS t").fetchone()["t"] else None
        org = conn.execute("SELECT name FROM organizations WHERE ein = %s", (ein,)).fetchone()
    return {"s": s, "filings": filings, "names": names, "biz": biz, "org": org, "providers": providers, "sfin": sfin}


def provider(ein: str) -> dict | None:
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('form5500_provider_totals') IS NOT NULL AS t").fetchone()["t"]:
            return None
        p = conn.execute("SELECT * FROM form5500_provider_totals WHERE ein = %s", (ein,)).fetchone()
        if not p:
            return None
        if conn.execute("SELECT to_regclass('form5500_provider_extra') IS NOT NULL AS t").fetchone()["t"]:
            sponsors = conn.execute("""SELECT sponsor_ein AS ein, name, state, comp, filings, y0, y1, codes FROM form5500_provider_sponsors
                                       WHERE ein = %s ORDER BY rk""", (ein,)).fetchall()
            years = conn.execute("SELECT year, comp, filings FROM form5500_provider_years WHERE ein = %s ORDER BY year DESC", (ein,)).fetchall()
            ex = conn.execute("SELECT codes, names FROM form5500_provider_extra WHERE ein = %s", (ein,)).fetchone() or {}
            names, codes = ex.get("names") or [], ex.get("codes")
            org = conn.execute("SELECT name FROM organizations WHERE ein = %s", (ein,)).fetchone()
            spons = conn.execute("SELECT name FROM form5500_sponsors WHERE ein = %s", (ein,)).fetchone()
            return {"p": p, "sponsors": sponsors, "years": years, "names": names, "codes": codes, "org": org, "as_sponsor": spons}
        # One scan of this provider's lines (the biggest providers have 80,000), aggregated here: four separate scans timed out under load.
        lines = conn.execute("""SELECT ack_id, year, kind, direct_comp, service_codes, name FROM form5500_providers WHERE ein = %s""", (ein,)).fetchall()
        fl = {r["ack_id"]: r for r in conn.execute("""SELECT ack_id, sponsor_ein, sponsor_name, sponsor_state FROM form5500_filings
                                                      WHERE ack_id = ANY(%s) AND sponsor_ein IS NOT NULL""", ([x["ack_id"] for x in lines],)).fetchall()}
        sp, yr, nm, codeset = {}, {}, {}, set()
        for x in lines:
            comp = x["direct_comp"] if x["kind"] == "paid" else None
            y = yr.setdefault(x["year"], {"year": x["year"], "comp": None, "acks": set()})
            y["acks"].add(x["ack_id"])
            if comp is not None:
                y["comp"] = (y["comp"] or 0) + comp
            nm[x["name"]] = nm.get(x["name"], 0) + 1
            codeset.update((x["service_codes"] or "").split())
            f = fl.get(x["ack_id"])
            if f:
                a = sp.setdefault(f["sponsor_ein"], {"ein": f["sponsor_ein"], "name": f["sponsor_name"], "state": f["sponsor_state"], "comp": None,
                                                     "acks": set(), "y0": x["year"], "y1": x["year"], "codes": set()})
                a["acks"].add(x["ack_id"])
                if comp is not None:
                    a["comp"] = (a["comp"] or 0) + comp
                a["codes"].update((x["service_codes"] or "").split())
                if x["year"] is not None:
                    a["y0"] = x["year"] if a["y0"] is None else min(a["y0"], x["year"])
                    a["y1"] = x["year"] if a["y1"] is None else max(a["y1"], x["year"])
        sponsors = sorted(({"ein": a["ein"], "name": a["name"], "state": a["state"], "comp": a["comp"], "filings": len(a["acks"]),
                            "y0": a["y0"], "y1": a["y1"], "codes": " ".join(sorted(a["codes"]))} for a in sp.values()),
                          key=lambda a: (-(a["comp"] or -1), -a["filings"]))[:200]
        years = sorted(({"year": y["year"], "comp": y["comp"], "filings": len(y["acks"])} for y in yr.values()),
                       key=lambda y: -(y["year"] or 0))
        names = [{"name": k, "n": v} for k, v in sorted(nm.items(), key=lambda kv: -kv[1])[:10]]
        codes = " ".join(sorted(codeset)) or None
        org = conn.execute("SELECT name FROM organizations WHERE ein = %s", (ein,)).fetchone()
    return {"s": s, "filings": filings, "names": names, "biz": biz, "org": org, "providers": providers, "sfin": sfin}


def provider(ein: str) -> dict | None:
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('form5500_provider_totals') IS NOT NULL AS t").fetchone()["t"]:
            return None
        p = conn.execute("SELECT * FROM form5500_provider_totals WHERE ein = %s", (ein,)).fetchone()
        if not p:
            return None
        sponsors = conn.execute("""SELECT f.sponsor_ein AS ein, max(f.sponsor_name) AS name, max(f.sponsor_state) AS state,
                                          sum(x.direct_comp) FILTER (WHERE x.kind = 'paid') AS comp,
                                          count(DISTINCT x.ack_id) AS filings, min(x.year) AS y0, max(x.year) AS y1,
                                          string_agg(DISTINCT x.service_codes, ' ') AS codes
                                   FROM form5500_providers x JOIN form5500_filings f USING (ack_id)
                                   WHERE x.ein = %s AND f.sponsor_ein IS NOT NULL
                                   GROUP BY f.sponsor_ein ORDER BY comp DESC NULLS LAST, filings DESC LIMIT 200""", (ein,)).fetchall()
        years = conn.execute("""SELECT year, sum(direct_comp) FILTER (WHERE kind = 'paid') AS comp, count(DISTINCT ack_id) AS filings
                                FROM form5500_providers WHERE ein = %s GROUP BY year ORDER BY year DESC""", (ein,)).fetchall()
        names = conn.execute("""SELECT name, count(*) AS n FROM form5500_providers WHERE ein = %s GROUP BY name
                                ORDER BY n DESC LIMIT 10""", (ein,)).fetchall()
        codes = conn.execute("SELECT string_agg(DISTINCT service_codes, ' ') AS c FROM form5500_providers WHERE ein = %s", (ein,)).fetchone()["c"]
        org = conn.execute("SELECT name FROM organizations WHERE ein = %s", (ein,)).fetchone()
        spons = conn.execute("SELECT name FROM form5500_sponsors WHERE ein = %s", (ein,)).fetchone()
    return {"p": p, "sponsors": sponsors, "years": years, "names": names, "codes": codes, "org": org, "as_sponsor": spons}


def provider_search(q: str, limit: int = 100) -> list[dict]:
    from loader.recalls import core
    digits = re.sub(r"\D", "", q)
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('form5500_provider_totals') IS NOT NULL AS t").fetchone()["t"]:
            return []
        if len(digits) == 9:
            return conn.execute("SELECT * FROM form5500_provider_totals WHERE ein = %s", (digits,)).fetchall()
        c = core(q)
        if len(c) < 3:
            return []
        return conn.execute("""SELECT * FROM form5500_provider_totals WHERE name_core LIKE %s
                               ORDER BY direct_latest DESC, direct_all DESC LIMIT %s""", (c + "%", limit)).fetchall()


def top_providers(limit: int = 50) -> list[dict]:
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('form5500_provider_totals') IS NOT NULL AS t").fetchone()["t"]:
            return []
        return conn.execute("SELECT * FROM form5500_provider_totals ORDER BY direct_latest DESC, direct_all DESC LIMIT %s", (limit,)).fetchall()


def person(state: str, name_norm: str) -> dict | None:
    with db.conn() as conn:
        if not _ok(conn):
            return None
        rows = conn.execute("""SELECT n.kind, n.name, f.ack_id, f.form, f.plan_year, f.plan_name, f.sponsor_name, f.sponsor_ein,
                                      f.sponsor_state, f.admin_name, f.date_received
                               FROM form5500_names n JOIN form5500_filings f ON f.ack_id = n.ack_id
                               WHERE n.name_norm = %s AND n.state = %s AND n.kind = ANY(%s)
                               ORDER BY f.plan_year DESC NULLS LAST, f.sponsor_name LIMIT 500""",
                            (name_norm, state, list(PEOPLE_KINDS))).fetchall()
    if not rows:
        return None
    return {"rows": rows, "person_name": rows[0]["name"], "state": state, "name_norm": name_norm}


# --- routes -------------------------------------------------------------------------------------

def _gate():
    if not PUBLIC:
        raise HTTPException(404)


@router.get("/form5500", response_class=HTMLResponse)
def hub_page(request: Request, q: str = Query("", max_length=120), state: str = Query("", max_length=2)):
    _gate()
    data = overview()
    if data is None:
        raise HTTPException(404)
    st = state.upper() if _STATE.match(state) else None
    found = search(q.strip(), st) if q.strip() or st else None
    return _render(request, "form5500.html", q=q, state=st or "", found=found, **data)


@router.get("/form5500/sponsor/{ein}", response_class=HTMLResponse)
def sponsor_page(request: Request, ein: str):
    _gate()
    if not re.fullmatch(r"\d{9}", ein):
        raise HTTPException(404)
    data = sponsor(ein)
    if not data:
        raise HTTPException(404)
    return _render(request, "form5500_sponsor.html", **data)


@router.get("/form5500/providers", response_class=HTMLResponse)
def providers_page(request: Request, q: str = Query("", max_length=120)):
    _gate()
    found = provider_search(q.strip()) if q.strip() else None
    return _render(request, "form5500_providers.html", q=q, found=found, top=top_providers() if found is None else [])


@router.get("/form5500/provider/{ein}", response_class=HTMLResponse)
def provider_page(request: Request, ein: str):
    _gate()
    if not re.fullmatch(r"\d{9}", ein):
        raise HTTPException(404)
    data = provider(ein)
    if not data:
        raise HTTPException(404)
    return _render(request, "form5500_provider.html", **data)


@router.get("/form5500/name/{key:path}", response_class=HTMLResponse)
def person_page(request: Request, key: str):
    _gate()
    state, _, name_norm = key.partition(":")
    if not _STATE.match(state) or not re.fullmatch(r"[a-z0-9 ]{3,120}", name_norm):
        raise HTTPException(404)
    data = person(state.upper(), name_norm)
    if not data:
        raise HTTPException(404)
    return _render(request, "form5500_name.html", **data)
