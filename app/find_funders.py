"""Who funds a cause, or organizations like one organization (owner, 2026-12-23: "funders of organizations like X", ranked
by total given, recency and number of grants). The MCP tool find_funders.

1. The similar nonprofits: a curated cause (app/causes.py), the caller's synonyms and NTEE codes, or, for an organization,
   its cause when its mission has one, else app.funders.similar().
2. Everyone who gave to them (org_funders), and for the best POOL of those, the grants themselves since SINCE_YEARS ago.
3. Score: half total cash given, a quarter how recent the last grant is, a quarter how many grants. Dollars and counts are
   on a log scale, so one hospital-sized grant doesn't outrank steady giving. Goods given in kind are shown, not scored.
   Grants count once per nonprofit per year: a company matching 300 employees' gifts lists 300 grants for one decision.

Public charities count as funders only when grants are most of what they spend and they gave to several similar nonprofits;
otherwise a hospital's own foundation would top every health cause. Sponsors of donor-advised funds (community
foundations included) are their own list, because the donors behind them choose the grants.
"""
from __future__ import annotations

import datetime as dt
import math

from app import causes, db, funders
from app.cache import ttl_lru

COHORT_MAX = 10000
POOL = 500                   # funders ranked in detail
SINCE_YEARS = 6
CHARITY_MIN_RECIPIENTS = 3
CHARITY_GRANT_SHARE = 0.4
KINDS = {"foundations": ("Private foundation", "Public charity"), "donor_advised": ("DAF sponsor",),
         "all": ("Private foundation", "Public charity", "DAF sponsor")}
LABEL = {"Private foundation": "Private foundation", "Public charity": "Grantmaking public charity",
         "DAF sponsor": "Donor-advised fund sponsor or community foundation"}


def _clean(words) -> tuple[str, ...]:
    out = []
    for w in words or ():
        w = " ".join(str(w).split())[:60]
        if len(w) > 2 and w.lower() not in out:
            out.append(w.lower())
    return tuple(out[:40])


@ttl_lru()
def cohort(cause: str, keywords: tuple[str, ...], codes: tuple[str, ...], state: str | None, ein: str | None) -> dict:
    """The similar nonprofits: {"eins", "matched_on"}."""
    text = cause
    if ein:
        with db.conn() as conn:
            me = conn.execute("SELECT name, mission FROM org_profile WHERE ein = %s", (ein,)).fetchone()
        text = f"{cause} {me['name']} {me['mission'] or ''}" if me else cause
    group = causes.match(text)
    params: dict = {"state": state, "lim": COHORT_MAX, "ein": ein}
    parts, on = [], []
    if group:
        parts.append(causes.condition(group, params))
        on += causes.GROUPS[group]["words"]
    for i, w in enumerate(keywords):
        params[f"k{i}"] = w
        parts.append(f"p.doc @@ phraseto_tsquery('english', %(k{i})s)")
        on.append(w)
    if codes:
        params["codes"] = list(codes)
        parts.append("p.ntee_code = ANY(%(codes)s)")
        on.append("NTEE " + ", ".join(codes))
    if ein and not parts:
        return {"eins": [r["ein"] for r in funders.similar(ein)["rows"] if not state or r["state"] == state],
                "matched_on": ["same NTEE category, similar size and mission"]}
    words = funders.topic_words(cause)
    if not group and words:                       # an unlisted cause: organizations using every word of it as well
        params["w"] = " & ".join(words)
        parts.append("p.doc @@ to_tsquery('english', %(w)s)")
        on.append(" + ".join(words))
    if not parts:
        return {"eins": [], "matched_on": []}
    with db.conn(timeout="20s") as conn:
        rows = conn.execute(f"""SELECT p.ein FROM org_profile p WHERE ({' OR '.join(parts)})
                                  AND (%(state)s::text IS NULL OR p.state = %(state)s) AND p.ein IS DISTINCT FROM %(ein)s
                                ORDER BY p.revenue DESC NULLS LAST, p.ein LIMIT %(lim)s""", params).fetchall()
    return {"eins": [r["ein"] for r in rows], "matched_on": on}


def score(total, n, last_year, most_total, most_n, newest) -> float:
    money = math.log(max(total or 0, 1)) / math.log(max(most_total or 0, 3))
    recent = max(0.0, 1 - (newest - (last_year or 0)) / 5)
    return 0.5 * money + 0.25 * recent + 0.25 * math.log(1 + (n or 0)) / math.log(1 + max(most_n or 0, 1))


def _rank(rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    newest, mt, mn = max(r["last_year"] for r in rows), max(r["total"] or 0 for r in rows), max(r["n_scored"] for r in rows)
    for r in rows:
        r["score"] = score(r["total"], r["n_scored"], r["last_year"], mt, mn, newest)
    return sorted(rows, key=lambda r: (-r["score"], r["grantor_ein"]))


@ttl_lru()
def ranked(eins: tuple[str, ...], kind: str = "foundations") -> dict:
    """{"rows": the best POOL funders in order, "found": how many gave, "donor_advised": how many sponsors}."""
    if not eins:
        return {"rows": [], "found": 0, "donor_advised": 0, "since": None}
    ids, own = list(eins), set(eins)
    since = dt.date.today().year - SINCE_YEARS
    with db.conn(timeout="45s") as conn:
        got = [dict(r) for r in conn.execute("""
            SELECT f.grantor_ein, max(f.grantor_name) AS name, max(f.grantor_kind) AS kind, sum(f.total) AS total,
                   sum(cardinality(f.years)) AS n_scored, count(*) AS recipients, max(f.last_year) AS last_year
            FROM org_funders f WHERE f.recipient_ein = ANY(%s) AND f.last_year >= %s GROUP BY 1""", (ids, since)).fetchall()]
        charities = [r["grantor_ein"] for r in got if r["kind"] == "Public charity" and r["grantor_ein"] not in own
                     and r["recipients"] >= min(CHARITY_MIN_RECIPIENTS, len(ids))]
        grantmakers = {r["ein"] for r in conn.execute("""
            SELECT p.ein FROM org_profile p JOIN (
                SELECT f.grantor_ein, sum(f.last_amount) FILTER (WHERE f.last_year >= p.latest_year - 1) AS given
                FROM org_funders f JOIN org_profile p ON p.ein = f.grantor_ein WHERE f.grantor_ein = ANY(%s) GROUP BY 1) g
              ON g.grantor_ein = p.ein WHERE p.expenses > 0 AND g.given >= %s * p.expenses""",
            (charities, CHARITY_GRANT_SHARE)).fetchall()}
        got = [r for r in got if r["kind"] != "Public charity" or r["grantor_ein"] in grantmakers]
        sponsors = sum(r["kind"] == "DAF sponsor" for r in got)
        mine = [r for r in got if r["kind"] in KINDS[kind]]
        pool = {r["grantor_ein"]: r for r in _rank(mine)[:POOL]}
        detail = conn.execute("""
            SELECT l.grantor_ein, sum(coalesce(g.cash_amount, 0)) AS total, sum(coalesce(g.noncash_amount, 0)) AS in_kind,
                   count(*) AS n_grants, count(DISTINCT (l.recipient_ein, l.tax_year)) AS n_scored,
                   count(DISTINCT l.recipient_ein) AS recipients, max(l.tax_year) AS last_year
            FROM grant_links l JOIN grants g ON g.id = l.grant_id JOIN filings f ON f.id = l.grantor_filing_id
            WHERE l.recipient_ein = ANY(%s) AND l.grantor_ein = ANY(%s) AND l.tax_year >= %s
              AND NOT coalesce(f.superseded, false) AND l.amount > 0 GROUP BY 1""", (ids, list(pool), since)).fetchall()
    rows = [{**pool[d["grantor_ein"]], **dict(d)} for d in detail]
    return {"rows": _rank(rows), "found": len(mine), "donor_advised": sponsors, "since": since}


def returns(grantors: list[str], since: int) -> dict[str, list[dict]]:
    """Each grantor's returns whose grants are in grant_links, newest first. A return that is loaded but not yet linked is
    left out, so the freshness gate sees it is missing and holds the figure."""
    out: dict[str, list[dict]] = {}
    with db.conn(timeout="20s") as conn:
        for f in conn.execute("""SELECT f.id, f.ein, f.object_id, f.filed_date, f.tax_year, f.form_type FROM filings f
                                 WHERE f.ein = ANY(%s) AND f.tax_year >= %s AND NOT coalesce(f.superseded, false)
                                   AND EXISTS (SELECT 1 FROM grant_links l WHERE l.grantor_ein = f.ein AND l.grantor_filing_id = f.id)
                                 ORDER BY f.tax_period_end DESC, f.object_id DESC""", (grantors, since)).fetchall():
            out.setdefault(f["ein"], []).append(dict(f))
    return out


def examples(grantors: list[str], eins: list[str], since: int, each: int = 5) -> dict[str, list[dict]]:
    """The similar nonprofits each funder gave the most to."""
    out: dict[str, list[dict]] = {}
    with db.conn(timeout="20s") as conn:
        for r in conn.execute("""SELECT * FROM (
                SELECT f.grantor_ein, f.recipient_ein, p.name, f.last_year,
                       row_number() OVER (PARTITION BY f.grantor_ein ORDER BY f.total DESC NULLS LAST, f.recipient_ein) AS n
                FROM org_funders f JOIN org_profile p ON p.ein = f.recipient_ein
                WHERE f.grantor_ein = ANY(%s) AND f.recipient_ein = ANY(%s) AND f.last_year >= %s) x WHERE n <= %s
                ORDER BY grantor_ein, n""", (grantors, eins, since, each)).fetchall():
            out.setdefault(r["grantor_ein"], []).append(dict(r))
    return out
