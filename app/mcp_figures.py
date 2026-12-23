"""Figures in MCP results (owner, 2026-12-23: "every result includes the source and filing date of each figure and a
link back to the FURP page and the original filing. The freshness check applies here too").

Two steps. scrub() takes every number that isn't an identifier or a year out of a result, so nothing goes out bare.
Then each tool adds `figures`, each one passed through the freshness gate (app/freshness): released with its value and
"source, filed <date>", or held, with the reason and the links and no value.
"""

from __future__ import annotations

import re
from decimal import Decimal

from app import db, freshness, public_api as api, slugs

KEEP = {"id", "cluster_id", "cik", "crd", "ein", "uei", "unitid", "page", "per_page", "tax_year", "year", "years",
        "first_year", "last_year", "registrant_id", "client_id", "lobbyist_id", "filing_id", "object_id", "rank",
        "zip", "cycle", "ruling_year", "irs_ruling_year"}
_MONEY = re.compile(r"\$\s?\d")
MAX_FIGURE_ROWS = 25


def scrub(obj, key: str | None = None):
    """A copy without figures: names, titles, places, dates, identifiers and links stay."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            s = scrub(v, str(k))
            if s is not None and s != {} and s != []:
                out[k] = s
        return out
    if isinstance(obj, (list, tuple)):
        return [s for s in (scrub(v, key) for v in obj) if s is not None and s != {}]
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, (int, float, Decimal)):
        return obj if key in KEEP else None
    if isinstance(obj, str) and _MONEY.search(obj):
        return None
    return obj


def release(rows: list[dict], values: tuple[str, ...], checks, source: str, verb: str = "filed") -> list[dict]:
    """rows -> figure entries. Each row carries "filed", its own "source" if it has one, the check columns, "label",
    "furp_url", "original_url" and the columns named in `values`."""
    if not rows:
        return []
    got = freshness.gate(rows, source=source, checks=checks, verb=verb)

    def base(r):
        return {k: r[k] for k in ("label", "tax_year", "furp_url", "original_url") if r.get(k) not in (None, "")}

    out = [{**base(r), "values": {v: r[v] for v in values if r.get(v) not in (None, "")}, "source": r["cite"]} for r in got.rows]
    out += [{**base(r), "held": f"Not released: {why}. Check the original filing."} for r, why in got.held]
    return out


def _filed_dates(filing_ids) -> dict:
    ids = sorted({i for i in filing_ids if i})
    if not ids:
        return {}
    with db.conn() as conn:
        return {r["id"]: r for r in conn.execute("SELECT id, ein, object_id, filed_date, tax_year FROM filings WHERE id = ANY(%s)",
                                                 (ids,)).fetchall()}


def _propublica(ein: str) -> str:
    return f"https://projects.propublica.org/nonprofits/organizations/{int(ein)}"


def _990(ein: str, f: dict, label: str, **values) -> dict:
    return {"label": label, "ein": ein, "object_id": f["object_id"], "filed": f.get("filed_date"), "tax_year": f.get("tax_year"),
            "source": f"IRS Form 990, tax year {f.get('tax_year')}", "furp_url": api.url(f"/filing/{f['id']}"),
            "original_url": _propublica(ein), **values}


_990_CHECK = [("irs990", {"ein": "ein", "object_ids": "object_id"})]
FINANCES = ("total_revenue", "total_expenses", "total_assets_eoy", "total_liabilities_eoy", "net_assets_eoy",
            "contributions", "officer_comp_total", "num_employees")


def org_figures(ein: str) -> dict:
    """The latest return's finances and pay."""
    from app import main
    data = main.cached_org(ein)
    filings = [f for f in (data or {}).get("filings") or [] if not f.get("superseded")]
    if not filings:
        return {"figures": []}
    latest = max(filings, key=lambda f: (f.get("tax_year") or 0, str(f.get("filed_date"))))
    name = data["org"]["name"]
    rows = [_990(ein, latest, f"{name}: finances", **{k: latest.get(k) for k in FINANCES})]
    values = list(FINANCES)
    people = (data.get("people_by_year") or {}).get(latest["tax_year"]) or []
    for p in sorted((p for p in people if not p.get("superseded") and p.get("total")), key=lambda p: -p["total"])[:15]:
        rows.append(_990(ein, latest, f"Pay: {p.get('name_raw')}, {p.get('title') or 'no title'}", total_pay=p["total"]))
    return {"figures": release(rows, tuple(values) + ("total_pay",), _990_CHECK, "IRS Form 990"),
            "earlier_years": f"Earlier years are on the page: {api.url('/org/' + ein)}"}


def org_grants(ein: str, limit: int = MAX_FIGURE_ROWS, offset: int = 0) -> dict:
    """Grants to and from the organization, each from the grantor's own return."""
    sql = """SELECT l.grantor_ein, l.recipient_ein, l.amount, l.purpose, l.filed_name, f.id AS fid, f.object_id, f.filed_date,
                    f.tax_year, f.org_name AS grantor_name
             FROM grant_links l JOIN filings f ON f.id = l.grantor_filing_id
             WHERE l.{side} = %s AND NOT coalesce(f.superseded, false) ORDER BY f.tax_year DESC, l.amount DESC NULLS LAST, l.grant_id LIMIT %s OFFSET %s"""
    out = {}
    for side, key in (("recipient_ein", "grants_received"), ("grantor_ein", "grants_made")):
        with db.conn() as conn:
            found = conn.execute(sql.format(side=side), (ein, limit + 1, offset)).fetchall()
        if len(found) > limit:
            out["next_offset"] = offset + limit
        rows = []
        for g in found[:limit]:
            to = g["filed_name"] or g["recipient_ein"]
            row = _990(g["grantor_ein"], {"id": g["fid"], "object_id": g["object_id"], "filed_date": g["filed_date"],
                                          "tax_year": g["tax_year"]},
                       f"Grant from {g['grantor_name']} to {to}" + (f" ({g['purpose']})" if g["purpose"] else ""),
                       amount=g["amount"])
            rows.append(row)
        out[key] = release(rows, ("amount",), _990_CHECK, "IRS Form 990")
    out["note"] = ("Only figures from a grantor's latest return are released; older grants are listed without amounts. "
                   f"All years: {api.url('/org/' + ein + '/funders')}")
    return out


def funder_rows(rows: list[dict], returns: dict[str, list[dict]], since: int) -> dict[str, dict]:
    """What each funder (app/find_funders.py) gave to the similar nonprofits, from all its linked returns since `since`.
    The gate holds a funder's figures when any newer return exists than the ones added up."""
    out = []
    for r in rows:
        used = returns.get(r["grantor_ein"]) or []
        latest = used[0] if used else {"id": 0, "object_id": None}
        row = _990(r["grantor_ein"], latest, r["grantor_ein"], cash_given=int(r["total"] or 0), in_kind_given=int(r["in_kind"] or 0) or None,
                   grants=int(r["n_grants"]), similar_nonprofits_funded=int(r["recipients"]))
        form = "990-PF" if latest.get("form_type") == "990PF" else "990"
        years = sorted({f["tax_year"] for f in used})
        row.update(object_id=[f["object_id"] for f in used], source=f"IRS Form {form}, tax years {years[0]} to {years[-1]}, latest"
                   if len(years) > 1 else f"IRS Form {form}, tax year {years[0]}" if years else f"IRS Form {form}")
        out.append(row)
    got = release(out, ("cash_given", "in_kind_given", "grants", "similar_nonprofits_funded"), _990_CHECK, "IRS Form 990")
    return {g.pop("label"): g for g in got}


def person_pay(cid: int) -> dict:
    from app import main
    data = main.cached_person(cid) or {}
    mine = sorted((r for r in data.get("rows") or [] if not r.get("superseded") and r.get("total")),
                  key=lambda r: (-(r.get("tax_year") or 0), -(r.get("total") or 0)))[:MAX_FIGURE_ROWS]
    dates = _filed_dates(r.get("filing_id") for r in mine)
    rows = []
    for r in mine:
        f = dates.get(r.get("filing_id"))
        if f:
            rows.append(_990(f["ein"], f, f"Reported pay from {r.get('org_name')}, {r.get('title') or 'no title'}",
                             total_pay=r["total"]))
    return {"figures": release(rows, ("total_pay",), _990_CHECK, "IRS Form 990")}


def person_donations(cid: int) -> list[dict]:
    from app import politics
    got = politics.person_contributions(cid, limit=MAX_FIGURE_ROWS) if politics.PUBLIC else None
    rows = [{"label": f"Contribution to {r.get('committee') or r['cmte_id']} by {r['name']} ({r.get('employer') or 'no employer given'})",
             "filed": r.get("tran_date"), "amount": r.get("amount"),
             "furp_url": api.url(f"/person/{cid}"),
             "original_url": (f"https://docquery.fec.gov/cgi-bin/fecimg/?{r['image_num']}" if r.get("image_num") else
                              f"https://www.fec.gov/data/committee/{r['cmte_id']}/")} for r in (got or {}).get("rows", [])]
    return release(rows, ("amount",), [("release", {"sources": ["fec"]})], "FEC individual contributions", verb="contribution dated")


def org_formd(ein: str) -> list[dict]:
    from app import corporate
    found = corporate.org_formd(ein)[:10] if corporate.PUBLIC else []
    rows = [{"label": f"Form D: {r['issuer_name']}", "cik": r["cik"], "accession": r["accession"], "filed": r["filing_date"],
             "amount_sold": r.get("amount_sold"), "offering_amount": r.get("offering_amount"),
             "furp_url": api.url(slugs.canonical("formd", str(r["cik"]), r["issuer_name"])),
             "original_url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={r['cik']}&type=D"} for r in found]
    return release(rows, ("amount_sold", "offering_amount"),
                   [("edgar", {"cik": "cik", "forms": ["D", "D/A"], "accession": "accession"})], "SEC Form D")
