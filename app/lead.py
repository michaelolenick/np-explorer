"""One plain-English lead sentence per record page (owner, 2026-12-11), built from the record's own data with SQL and string templates, no AI.

The sentence opens the page above the tables, is the meta description, and its name plus key fact is the title tag. Every figure comes from the same
records the page shows. Where a fact depends on matching a name across datasets (FEC donations of a donor page, SEC selling-stockholder rows), the
wording says what the match is. Never raises: a missing fact is left out, and with nothing to say the function returns None.

    person(cluster, data, extras)  org(data, everyone, extras)  donor(data)  fund(data)  -> {"sentence": str, "title": str} | None
"""
from __future__ import annotations

import re

from app import db

PARTY = {"REP": "Republican", "DEM": "Democratic", "LIB": "Libertarian", "GRE": "Green Party", "IND": "independent", "NPA": "independent", "CON": "Constitution Party"}


_ROMAN = re.compile(r"\b(Ii|Iii|Iv|Vi|Vii|Viii|Ix|Xi|Xii|Xiii)\b")


def _name(s):
    import html
    s = html.unescape((s or "")).strip()
    s = s.title() if s.isupper() else s
    return _ROMAN.sub(lambda m: m.group(1).upper(), s)


def _money(v) -> str:
    v = float(v or 0)
    if v >= 1e9:
        return f"${v / 1e9:.1f} billion"
    if v >= 1e6:
        return f"${v / 1e6:.1f} million"
    return f"${v:,.0f}"


def _years(a, b) -> str:
    a, b = a or b, b or a
    return "" if not a else (f"{a}" if a == b else f"{a} to {b}")


def _norm(s: str) -> str:
    s = (s or "").upper().replace("&", " AND ")
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]+", " ", s)).strip()


def _title_case_place(city, state) -> str:
    city = (city or "").title()
    return ", ".join(x for x in (city, state) if x)


def sec_holdings(name: str) -> dict | None:
    """Selling-stockholder rows (sellers.holders) with exactly this normalized name: the biggest offering, and how many issuers."""
    n = _norm(name)
    if len(n) < 5 or " " not in n:
        return None
    try:
        with db.conn() as conn:
            conn.execute("SET LOCAL statement_timeout = 1500")
            if conn.execute("SELECT to_regclass('sellers.holders') AS t").fetchone()["t"] is None:
                return None
            r = conn.execute("""SELECT issuer, shares_offered, form, filed, (SELECT count(DISTINCT cik) FROM sellers.holders WHERE name_norm = %s) AS issuers
                                FROM sellers.holders WHERE name_norm = %s AND kind = 'person' AND shares_offered IS NOT NULL
                                ORDER BY filed DESC, shares_offered DESC LIMIT 1""", (n, n)).fetchone()
    except Exception:  # noqa: BLE001 - an extra fact; never fail the page
        return None
    return dict(r) if r else None


def _sec_clause(h, same_name=True) -> str:
    if not h:
        return ""
    more = f" and {h['issuers'] - 1} other issuer{'s' if h['issuers'] > 2 else ''}" if h["issuers"] and h["issuers"] > 1 else ""
    who = "a person of the same name as" if same_name else ""
    return f"SEC filings name {who + ' ' if who else ''}a selling stockholder offering {int(h['shares_offered']):,} shares of {_name(h['issuer'])}{more}"


def fec_by_party(where_sql: str, params: tuple) -> dict | None:
    """Itemized FEC gifts for a donor selection, by party of the receiving committee: {"total", "first", "last", "party", "party_total"}."""
    try:
        with db.conn() as conn:
            conn.execute("SET LOCAL statement_timeout = 2500")
            rows = conn.execute(f"""SELECT coalesce(cm.party, '') AS party, sum(c.amount) AS total, min(c.cycle) AS first, max(c.cycle) AS last
                FROM fec_contributions c LEFT JOIN fec_committees cm ON cm.cycle = c.cycle AND cm.cmte_id = c.cmte_id
                WHERE {where_sql} AND c.memo_cd IS DISTINCT FROM 'X' GROUP BY 1""", params).fetchall()
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return None
    total = sum(float(r["total"] or 0) for r in rows)
    if total <= 0:
        return None
    by = {}
    for r in rows:
        by[PARTY.get(r["party"])] = by.get(PARTY.get(r["party"]), 0) + float(r["total"] or 0)
    named = {k: v for k, v in by.items() if k}
    top = max(named.items(), key=lambda kv: kv[1], default=(None, 0))
    first = min(r["first"] for r in rows)
    last = max(r["last"] for r in rows)
    return {"total": total, "first": first, "last": last, "party": top[0] if top[1] >= 0.6 * total else None}


def _gave(f) -> str:
    to = f"{f['party']} committees" if f["party"] else "political committees"
    yrs = _years(f["first"], f["last"])
    return f"gave {_money(f['total'])} to {to}" + (f" from {yrs}" if yrs else "")


def _pack(name, sentence, fact) -> dict:
    sentence = re.sub(r"\s+", " ", sentence).strip()
    sentence = re.sub(r"\.\.+(?=\s|$)", ".", sentence)
    return {"sentence": sentence[:600], "title": (f"{name}: {fact}" if fact else name)[:110]}


def person(c: dict, data: dict, extras: dict) -> dict | None:
    name = _name(c.get("display_name"))
    if not name:
        return None
    st = (c.get("states") or [None])[0]
    rows = data.get("rows") or []
    org = None
    names = data.get("org_names") or {}
    if rows:
        org = _name(rows[0].get("org_name") or names.get(rows[0].get("ein")))
    elif c.get("orgs"):
        org = _name(c["orgs"][0])
    title = (c.get("latest_title") or "").strip().lower()
    n_orgs = c.get("n_orgs") or 0
    total = (data.get("lifetime") or {}).get("total") or 0
    yrs = _years(c.get("first_year"), c.get("last_year"))
    first = None
    if title and org:
        first = f"was listed as {title} of {org}" + (f" and {n_orgs - 1} other nonprofit{'s' if n_orgs > 2 else ''}" if n_orgs > 1 else "")
    elif n_orgs:
        first = f"appears in the filings of {n_orgs} nonprofit{'s' if n_orgs != 1 else ''}"
    if first and yrs:
        first += f" ({yrs})"
    parts = [first] if first else []
    if total:
        parts.append(f"was reported paid {_money(total)} in total")
    f = None
    try:
        f = fec_by_party("EXISTS (SELECT 1 FROM fec_person_links l WHERE l.cluster_id = %s AND l.cycle = c.cycle AND l.sub_id = c.sub_id)", (c["id"],))
    except Exception:  # noqa: BLE001
        f = None
    if f:
        parts.append(_gave(f))
    for key, label in (("lobbying", "is a registered federal lobbyist"), ("payroll", "appears in public payroll records")):
        if extras.get(key):
            parts.append(label)
    h = sec_holdings(name)
    if not parts and not h:
        return None
    who = f"{name}{' of ' + st if st and len(st) == 2 else ''}"
    s = f"{who} " + _join(parts) + "."
    if h:
        s += " " + _sec_clause(h) + "."
    fact = (f"{title.title()} at {org}" if title and org else "") or (f"{_money(total)} in reported pay" if total else "") or (f"{n_orgs} nonprofit roles" if n_orgs else "")
    if f:
        fact = (fact + ", " if fact else "") + f"{_money(f['total'])} in donations"
    return _pack(name, s, fact)


def _join(parts: list[str]) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def org(data: dict, everyone: list, extras: dict) -> dict | None:
    o, h = data["org"], data.get("headline")
    name = _name(o.get("name"))
    if not name:
        return None
    where = _title_case_place(o.get("city"), o.get("state"))
    ein = o["ein"]
    s = f"{name} is a nonprofit{' in ' + where if where else ''} (EIN {ein[:2]}-{ein[2:]})"
    if h and h.get("total_revenue") is not None:
        s += f" that reported {_money(h['total_revenue'])} in revenue for {h['tax_year']}"
    s += "."
    paid = [p for p in everyone if p.get("total")]
    top = max(paid, key=lambda p: p.get("total") or 0, default=None)
    if top:
        s += f" Its highest-paid listed person is {_name(top.get('display_name') or top.get('name_raw'))} at {_money(top['total'])}."
    elif everyone:
        s += f" {len(everyone):,} officers and directors are listed."
    also = [label for key, label in (("fed", "federal awards"), ("lobby", "federal lobbying"), ("committees", "political committees"), ("formd_rows", "SEC Form D filings")) if extras.get(key)]
    if also:
        s += f" It also appears in {_join(also)} records."
    fact = (f"{_money(h['total_revenue'])} revenue ({h['tax_year']})" if h and h.get("total_revenue") is not None else "") or (f"{len(everyone):,} people listed" if everyone else "")
    if top and fact:
        fact += f", top pay {_money(top['total'])}"
    return _pack(name, s, fact)


def donor(d: dict) -> dict | None:
    name = _name(d.get("donor_name"))
    rows = d.get("rows") or []
    if not name or not rows:
        return None
    r0 = rows[0]
    where = _title_case_place(r0.get("city"), r0.get("state"))
    z = d.get("zip5")
    f = fec_by_party("c.name_norm = %s AND c.zip5 IS NOT DISTINCT FROM %s", (d["name_norm"], z))
    if f:
        s = f"{name}{' of ' + where if where else ''} {_gave(f)}"
        fact = f"{_money(f['total'])} in political donations"
    else:
        s = f"{name}{' of ' + where if where else ''} has {len(rows):,} itemized federal campaign contributions on record, totaling {_money(d.get('total'))}"
        fact = f"{_money(d.get('total'))} in political donations"
    emp = (r0.get("employer") or "").strip()
    if emp and emp.upper() not in ("N/A", "NONE", "RETIRED", "SELF", "SELF-EMPLOYED", "NOT EMPLOYED", "UNEMPLOYED", "REQUESTED"):
        s += f" (employer listed: {_name(emp)})"
    s += "."
    h = sec_holdings(name)
    if h:
        s += " " + _sec_clause(h) + "."
    return _pack(name, s, fact)


def fund(d: dict) -> dict | None:
    lt = d.get("latest") or {}
    name = _name(lt.get("fund_name"))
    if not name:
        return None
    ad = d.get("adviser") or {}
    mgr = _name(ad.get("business_name") or ad.get("legal_name"))
    where = _title_case_place(ad.get("city"), ad.get("state"))
    kind = (lt.get("fund_type") or "private fund").lower()
    s = f"{name} is a {kind}" + (f" managed by {mgr}" if mgr else "") + (f" of {where}" if where else "")
    bits = []
    if lt.get("gav"):
        bits.append(f"reported {_money(lt['gav'])} in gross assets in {lt['year']}")
    if lt.get("owners"):
        bits.append(f"{int(lt['owners']):,} investors")
    s += (" and " + _join(bits)) if bits else ""
    s += " on its SEC Form ADV."
    fact = (f"{_money(lt['gav'])} private fund" if lt.get("gav") else "private fund") + (f" managed by {mgr}" if mgr else "")
    return _pack(name, s, fact)
