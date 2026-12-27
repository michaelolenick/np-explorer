"""Everywhere a person is named (owner, 2026-11-29). /who?q=<name>: every record that names the person, from the
people index (person_index, loader/people_index.py), grouped by likely person and then by record type, with name
variants (nicknames, transliterations, -ev/-yev endings) labeled. /who/person/{id} shows one person's records;
/who/company shows a company's other officers, other companies at the same address, and everything sharing its
EIN or company number.

The index holds, per person-record, a surname key (`sk`, folds Dokuchaev/Dokuchayev/Dokuchaiev/Dokuchaeva) and the
cleaned first name. A query becomes: sk = key(surname) AND first IN (exact + variants + initial). Index lookups only,
so it is fast for any name; a very common name is capped and the page says so.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from urllib.parse import quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import db, nicknames
from app.cache import ttl_lru

router = APIRouter()

CAP = 6000            # rows read for one name; a common name says "capped"
PER_GROUP = 12        # records shown inline per person before "all records"
TIMEOUT_MS = 6000

# Transliteration groups: spellings of one given name across alphabets, plus the short forms people go by.
TRANSLIT = [
    "andrew andy drew andre andrei andrey andriy andrii andrej andrzej andreas andres",
    "alexander alex alexandr aleksandr oleksandr aleksander alexei alexey aleksei aleksey oleksii sasha sandy",
    "dmitry dmitri dmitriy dmytro dimitri dimitry dmitrii dima",
    "sergey sergei serge serhiy serhii sergej",
    "mikhail michael mikhael mykhailo misha mike michail",
    "vladimir volodymyr vladimr vlad volodya",
    "yuri yury yuriy iurii yurii george jurij",
    "nikolay nikolai nicholas nikolas mykola nick kolya",
    "ivan john jan ioann yan johann",
    "pavel paul pavlo pavol pawel",
    "viktor victor wiktor",
    "evgeny eugene yevgeny evgeniy evgeni yevgeniy eugen jevgeni",
    "oleg olegs",
    "anatoly anatoliy anatolii anatolij",
    "konstantin constantine kostya kostiantyn",
    "maksim maxim maxime maximilian max",
    "igor ihor",
    "anastasia anastasiya nastya anastasiia",
    "olga olha",
    "elena yelena helen helena lena alena jelena",
    "tatiana tatyana tetiana tanya",
    "natalia natalya nataliya natalie natasha",
    "ekaterina yekaterina katherine catherine katya kate katie",
    "irina iryna irene",
    "svetlana sveta svitlana",
    "mohammed muhammad mohamed mohammad mohamad mehmet muhammed",
    "ahmed ahmad ahmet",
    "ali aly",
    "jose joseph josef joe",
    "juan john jon johan",
    "wei way",
    "robert bob bobby rob roberto",
    "william bill billy will willie wm",
    "richard rick dick rich ricardo",
    "james jim jimmy jamie jaime",
    "thomas tom tommy tomas",
    "elizabeth liz beth betty elisabeth elisabetta",
    "margaret maggie meg peggy margarita",
    "stephen steven steve stefan stephan",
    "christopher chris christoph cristopher kristopher",
    "jennifer jen jenny",
    "david dave davey davide",
    "daniel dan danny",
    "joshua josh",
    "peter pete petr pyotr piotr pedro",
    "stanislav stanislaw stas",
    "boris borys",
    "denis denys dennis",
    "artem artyom artemiy",
    "roman romain",
    "ilya ilia elijah elias",
    "gennady gennadiy gennadii",
    "vasily vasiliy vasyl basil",
    "grigory grigoriy hryhoriy gregory greg grigori",
    "leonid leonard len",
    "valery valeriy valeri valerii",
    "alexandra aleksandra sasha alexa",
    "yulia yuliya iuliia julia julie",
    "marina maryna",
    "galina halyna",
    "ludmila lyudmila liudmila lyudmyla",
    "vera viera",
]
_TR: dict[str, set[str]] = defaultdict(set)
for _g in TRANSLIT:
    _ws = set(_g.split())
    for _w in _ws:
        _TR[_w] |= _ws
for _formal, _shorts in nicknames.FORMAL.items():          # nicknames: andrew <-> andy, drew
    _ws = {_formal, *_shorts.split()}
    for _w in _ws:
        if _w:
            _TR[_w] |= _ws

NICK_FORMS = {f: set(s.split()) for f, s in nicknames.FORMAL.items()}

# What each source is, and which group of the results it belongs to. (group, label)
SRC = {
    "p990": ("990s", "Nonprofit 990 filings"),
    "formd": ("funds", "Form D (private fund / issuer)"), "advown": ("funds", "Form ADV (adviser owner)"),
    "iapd": ("funds", "Investment adviser / broker (IAPD)"), "secins": ("funds", "SEC insider (Section 16)"), "secsell": ("funds", "Selling stockholder (SEC resale filing)"),
    "secfn": ("funds", "Named in an SEC resale-filing footnote"),
    "fund": ("funds", "Form D / ADV person"),
    "aklic": ("companies", "Alaska license holder"), "sos": ("companies", "State business registration"), "agent": ("companies", "State registered agent"),
    "ukoff": ("companies", "UK Companies House officer"), "ukpsc": ("companies", "UK person with significant control"),
    "uktrustee": ("companies", "UK charity trustee"), "epost": ("companies", "990-N small-nonprofit officer"),
    "fecdon": ("donations", "Political donor (FEC)"), "donor990": ("donations", "Donor on a 990 Schedule B"),
    "fecraw": ("donations", "Political contributions (FEC, itemized)"),
    "awards": ("awards", "Federal award recipient"), "usaoff": ("awards", "Officer of a federal award recipient"),
    "payroll": ("other", "Government payroll"), "patinv": ("other", "Patent inventor"), "lobby": ("other", "Federal lobbyist"),
    "optpay": ("other", "Open Payments (clinician)"), "tm": ("other", "Trademark owner"), "wiki": ("other", "Wikipedia / Wikidata"),
}
GROUPS = [("990s", "Nonprofit filings (990s)"), ("funds", "Funds, advisers and SEC filings"),
          ("companies", "Companies and registrations"), ("donations", "Political and charitable donations"),
          ("awards", "Federal awards"), ("other", "Other records")]
NOT_SEARCHED = [
    "Form 5500 retirement-plan signers and preparers (names appear only as signature fields)",
    "Grant recipients named only as organizations (people are found through the 990, Form D and company records above)",
    "News and event mentions (GDELT)",
    "Names that appear only inside free-text fields (descriptions, memo lines, patent abstracts)",
    "Records from sources FURP has not loaded: county and municipal property, court, voter and licensing records outside the listed states",
]


_ready = {"at": 0.0, "ok": False}


def ready() -> bool:
    """The index is complete: loader.people_index writes a '_complete' row last. Until then /who says it is being built
    and the normal search leaves the line out, so a half-loaded index never shows as the whole picture."""
    import time
    if time.monotonic() - _ready["at"] < 60:
        return _ready["ok"]
    try:
        with db.conn() as c:
            ok = bool(c.execute("SELECT 1 FROM person_index_sources WHERE src = '_complete'").fetchone())
    except Exception:  # noqa: BLE001
        ok = False
    _ready.update(at=time.monotonic(), ok=ok)
    return ok


def clean(s: str) -> str:
    return re.sub(r"[^a-z ]+", " ", (s or "").lower()).strip()


def parse(q: str) -> tuple[str, str, str, str] | None:
    """(first, last, middle, surname key) from what was typed, through the same SQL as the index."""
    q = (q or "").strip()[:100]
    if not q:
        return None
    with db.conn() as c:
        r = c.execute("SELECT p[1] f, p[2] l, p[3] m, pk_skey(p[2]) k FROM (SELECT pk_parts(%s) p) x", (q,)).fetchone()
    if not r:
        return None
    if not r["l"]:                                    # one word: a surname
        w = clean(q)
        with db.conn() as c:
            k = c.execute("SELECT pk_skey(%s) k", (w,)).fetchone()["k"]
        return ("", w.replace(" ", ""), "", k)
    return (r["f"], r["l"], r["m"], r["k"])


def first_variants(first: str) -> dict[str, str]:
    """{given name: label} for what a first name can stand for. exact first, then nicknames and spellings."""
    out: dict[str, str] = {}
    if not first:
        return out
    out[first] = "exact"
    for w in sorted(_TR.get(first, set())):
        if w != first:
            out[w] = "nickname" if (first in NICK_FORMS.get(w, ()) or w in NICK_FORMS.get(first, ())
                                    or nicknames.first_equiv(first, w)) else "spelling"
    return out


COLS = "id, src, ref, name, first, last, mid, sk, org, org_key, role, state, city, addr_key, birth, y1, y2, amount, rank"


def fetch(sk: str, firsts: list[str], state: str | None = None, cap: int = CAP) -> tuple[list[dict], bool]:
    """Index rows for a surname key and a set of first names ([] = any). (rows, capped)."""
    where, params = "sk = %(sk)s", {"sk": sk, "cap": cap + 1}
    if firsts:
        initials = sorted({f[0] for f in firsts if f})
        where += " AND (first = ANY(%(f)s) OR first = ANY(%(i)s))"
        params.update(f=firsts, i=initials)
    if state:
        where += " AND (state = %(st)s OR state IS NULL)"
        params["st"] = state.upper()[:2]
    sql = f"SELECT {COLS} FROM person_index WHERE {where} ORDER BY rank DESC, coalesce(y2, y1) DESC NULLS LAST LIMIT %(cap)s"
    try:
        with db.conn(timeout=TIMEOUT_MS) as c:
            rows = c.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001 - a very common name: take the first rows the index gives
        with db.conn(timeout=TIMEOUT_MS) as c:
            rows = c.execute(f"SELECT {COLS} FROM person_index WHERE {where} LIMIT %(cap)s", params).fetchall()
    return rows[:cap], len(rows) > cap


def tier(row: dict, qf: str, ql: str, variants: dict[str, str]) -> tuple[int, str]:
    """(sort tier, label). 1 exact name, 2 given-name variant, 3 first initial only, 4 spelled differently."""
    same_last = row["last"] == ql
    f = row["first"] or ""
    if not qf:
        return (1, "exact surname") if same_last else (4, "spelling variant of surname")
    if f == qf:
        return (1, "exact") if same_last else (4, "surname spelled differently")
    if f in variants:
        lab = variants[f]
        return (2, f"given name: {lab}") if same_last else (4, f"surname spelled differently, given name: {lab}")
    if len(f) == 1 and any(v.startswith(f) for v in variants):
        return (3, "first initial only") if same_last else (4, "initial, surname spelled differently")
    return (5, "other")



def fec_rows(qf: str, lasts: list[str], variants: dict[str, str], timeout_ms: int = 4000) -> tuple[list[dict], bool]:
    """Itemized FEC contributions by exact normalized name (indexed, so fast), one row per donor-place-employer.
    (rows, skipped): skipped when the name is so common the lookup timed out."""
    if not qf or not lasts:
        return [], False
    names = sorted({f"{f} {l}" for f in variants for l in lasts[:6]})[:80]
    try:
        with db.conn(timeout=timeout_ms) as c:
            got = c.execute("""SELECT name_norm, city, state, zip5, employer, occupation, count(*) AS n, sum(amount) AS total,
                                      min(cycle) AS y1, max(cycle) AS y2
                               FROM fec_contributions WHERE name_norm = ANY(%s) AND memo_cd IS DISTINCT FROM 'X'
                               GROUP BY name_norm, city, state, zip5, employer, occupation
                               ORDER BY sum(amount) DESC NULLS LAST LIMIT 80""", (names,)).fetchall()
    except Exception:  # noqa: BLE001 - too many rows for this name: say so rather than guess
        return [], True
    out = []
    for i, g in enumerate(got):
        first, _, last = g["name_norm"].partition(" ")
        last = last.split(" ")[-1]
        out.append({"id": -(i + 1), "src": "fecraw", "ref": f"{g['zip5']}|{g['name_norm']}", "name": g["name_norm"].title(), "first": first,
                    "last": last, "mid": "", "sk": "", "org": g["employer"], "org_key": None,
                    "role": f"political donor ({g['n']} contributions" + (f"; {g['occupation'].title()}" if g.get("occupation") else "") + ")",
                    "state": g["state"], "city": g["city"], "addr_key": None, "birth": None, "y1": g["y1"], "y2": g["y2"],
                    "amount": g["total"], "rank": 1})
    return out, False


# ---- grouping rows into likely persons -------------------------------------------------------------------------------

def group_rows(rows: list[dict]) -> list[list[dict]]:
    """Union-find. Two records are the same likely person when the surname key and first initial agree and they share
    a birth month, a company (EIN or company number), an address, or a city. A group holds one middle initial at most,
    so "Andrei X" and "Andrei Y" never end up together through a shared company."""
    n = len(rows)
    parent = list(range(n))
    mids = [({(r.get("mid") or "")[:1]} - {""}) for r in rows]

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i, j):
        a, b = find(i), find(j)
        if a == b or len(mids[a] | mids[b]) > 1:
            return
        parent[a] = b
        mids[b] = mids[a] | mids[b]

    buckets: dict[tuple, int] = {}
    for i, r in enumerate(rows):
        base = (r["sk"], (r["first"] or "")[:1])
        feats = []
        if r.get("birth"):
            feats.append(("b", r["birth"]))
        if r.get("org_key"):
            feats.append(("o", r["org_key"]))
        if r.get("addr_key"):
            feats.append(("a", r["addr_key"]))
        if r.get("city") and r.get("state"):
            feats.append(("c", (r["state"], r["city"].lower())))
        for f in feats:
            key = base + f
            j = buckets.get(key)
            if j is None:
                buckets[key] = i
            else:
                union(i, j)
    comp: dict[int, list[dict]] = defaultdict(list)
    for i, r in enumerate(rows):
        comp[find(i)].append(r)
    return list(comp.values())


def yrs(r: dict) -> str:
    a, b = r.get("y1"), r.get("y2")
    if a and b and a != b:
        return f"{a}–{b}"
    return str(a or b or "")


def src_url(r: dict) -> str | None:
    """The page that shows the record itself, when FURP has one."""
    s, ref = r["src"], r.get("ref") or ""
    try:
        if s in ("sos", "agent") and "|" in ref:
            st, eid = ref.split("|", 1)
            return f"/business/{st}/{quote(eid, safe='')}"
        if s in ("ukoff",) and ref:
            return f"/uk/officer/{quote(ref, safe='')}"
        if s == "ukpsc" and r.get("org_key"):
            return f"/uk/company/{quote(r['org_key'], safe='')}"
        if s == "uktrustee" and ref:
            return f"/uk/trustee/{quote(ref, safe='')}"
        if s == "patinv" and ref:
            return f"/inventor/{quote(ref, safe='')}"
        if s == "lobby" and ref:
            return f"/lobbying/lobbyist/{quote(ref, safe='')}"
        if s in ("secsell", "secfn") and ref:
            return "/sellers/holder?key=" + quote(ref, safe="")
        if s == "secins" and ref:
            return f"/corporate/insider/{quote(ref, safe='')}"
        if s in ("epost", "donor990") and r.get("org_key"):
            return f"/org/{r['org_key']}"
        if s == "aklic" and ":" in ref:
            from app import alaska
            return alaska.key_url(ref)
        if s == "optpay" and ref:
            return f"/openpayments/recipient/{quote(ref, safe='')}"
        if s == "payroll":
            return "/pay/search?q=" + quote(r["name"])
        if s == "fecdon" and "|" in ref:
            zip5, nn = ref.split("|", 1)
            return f"/politics/donor/{zip5}/{quote(nn.replace(' ', '-'))}"
        if s == "tm" and r.get("org_key"):
            return f"/trademarks/owner/{quote(r['org_key'], safe='')}"
        if s == "wiki" and ref:
            return f"https://www.wikidata.org/wiki/{ref}"
        if s == "iapd" and ref:
            return f"https://adviserinfo.sec.gov/individual/summary/{ref}"
    except Exception:  # noqa: BLE001
        return None
    return None


def company_url(r: dict) -> str | None:
    return ("/who/company?key=" + quote(r["org_key"], safe="")) if r.get("org_key") else None



_HONORIFIC = re.compile(r"^(mr|mrs|ms|miss|mx|dr|prof|sir|dame|lord|lady)\.? +", re.I)


def decorate(rows: list[dict], qf: str, ql: str, variants: dict[str, str]) -> None:
    for r in rows:
        r["name"] = _HONORIFIC.sub("", r["name"])
        if not r.get("org") and r["src"] in ("ukpsc", "ukoff") and r.get("org_key"):
            r["org"] = "UK company " + r["org_key"]              # Companies House basic data has no row for this number
        r["tier"], r["label"] = tier(r, qf, ql, variants)
        r["group"], r["type"] = SRC.get(r["src"], ("other", r["src"]))
        r["years"] = yrs(r)
        r["url"] = src_url(r)
        r["curl"] = company_url(r)


def person_cards(rows: list[dict]) -> list[dict]:
    cards = []
    for g in group_rows(rows):
        g.sort(key=lambda r: (r.get("tier", 9), -(r.get("rank") or 0), -(r.get("y2") or r.get("y1") or 0)))
        best = min(r.get("tier", 9) for r in g)
        names = Counter(r["name"] for r in g)
        by_group = defaultdict(list)
        for r in g:
            by_group[r["group"]].append(r)
        places = Counter(f"{r['city'].title()}, {r['state']}" if r.get("city") and r.get("state") else (r.get("state") or "") for r in g)
        places.pop("", None)
        orgs = list(dict.fromkeys(r["org"] for r in g if r.get("org")))
        births = sorted({r["birth"] for r in g if r.get("birth")})
        cards.append(dict(anchor=next((r["id"] for r in g if r["id"] > 0), 0), name=names.most_common(1)[0][0].title() if names.most_common(1)[0][0].isupper() else names.most_common(1)[0][0],
                          tier=best, label=g[0]["label"], n=len(g), rows=g, by_group=by_group,
                          groups={k: len(v) for k, v in by_group.items()}, places=[p for p, _ in places.most_common(3)],
                          orgs=orgs[:4], born=(f"{births[0] % 100:02d}/{births[0] // 100}" if births and births[0] % 100 else (str(births[0] // 100) if births else None)),
                          aka=[n.title() if n.isupper() else n for n in list(names)[:4]]))
    cards.sort(key=lambda c: (c["tier"], -c["n"]))
    return cards


@ttl_lru()
def search(q: str, state: str | None = None) -> dict:
    p = parse(q)
    if not p or len(p[1]) < 2:
        return {"q": q, "cards": [], "total": 0, "capped": False, "parsed": None}
    qf, ql, qm, sk = p
    variants = first_variants(qf)
    rows, capped = fetch(sk, list(variants) if qf else [], state)
    lasts = list(dict.fromkeys([ql] + [r["last"] for r in sorted(rows, key=lambda r: r["last"] != ql)]))[:6]
    fec, fec_skipped = fec_rows(qf, lasts, variants)
    if state:
        fec = [r for r in fec if (r["state"] or "").upper() == state.upper()]
    rows = rows + fec
    from app import suppress                                   # the suppression list applies here too (2026-12-03)
    rows = [r for r in rows if not suppress.is_suppressed_name(r.get("name") or "")]
    decorate(rows, qf, ql, variants)
    rows = [r for r in rows if r["tier"] <= 4]
    cards = person_cards(rows)
    extra = nine_ninety(q, state)
    cards = extra + cards if extra else cards
    cards.sort(key=lambda c: (c["tier"], -c["n"]))
    spell = Counter(r["last"] for r in rows)
    return {"q": q, "cards": cards, "total": len(rows) + sum(c["n"] for c in extra), "capped": capped,
            "parsed": {"first": qf, "last": ql, "mid": qm, "key": sk}, "variants": {k: v for k, v in variants.items() if v != "exact"},
            "spellings": [k for k, _ in spell.most_common(8)], "state": state, "fec_skipped": fec_skipped}


def nine_ninety(q: str, state: str | None) -> list[dict]:
    """The 990 and Form D / ADV people the older search already finds, as cards (their own pages)."""
    try:
        from app import queries
        res = queries.search_people(q, {"state": state.upper()} if state else {}, 1, with_fund=True)
    except Exception:  # noqa: BLE001
        return []
    cards = []
    for r in res["results"]:
        if r.get("band", 1) > 2:
            continue
        fund = bool(r.get("fund"))
        row = {"id": 0, "src": "fund" if fund else "p990", "name": r["display_name"], "org": ", ".join((r.get("orgs") or [])[:2]) or None,
               "role": r.get("latest_title"), "state": ", ".join(r.get("states") or []) if not fund else r.get("state"), "years":
               (f"{r['first_year']}–{r['last_year']}" if r.get("first_year") and r.get("last_year") and r["first_year"] != r["last_year"] else str(r.get("last_year") or "")),
               "url": r.get("url") or f"/person/{r['id']}", "curl": None, "label": "exact" if r.get("band") == 1 else "given name / middle name variant",
               "tier": 1 if r.get("band") == 1 else 2, "amount": r.get("max_comp")}
        row["group"], row["type"] = SRC[row["src"]]
        cards.append(dict(anchor=0, name=r["display_name"], tier=row["tier"], label=row["label"], n=r.get("n_filings") or 1, rows=[row],
                          by_group={row["group"]: [row]}, groups={row["group"]: r.get("n_filings") or 1}, places=[row["state"]] if row["state"] else [],
                          orgs=(r.get("orgs") or [])[:3], born=None, aka=[], direct=row["url"]))
    return cards


# ---- routes ----------------------------------------------------------------------------------------------------------

def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, **ctx)


@router.get("/who", response_class=HTMLResponse)
def who_page(request: Request, q: str = Query("", max_length=100), state: str = Query("", max_length=2)):
    res = search(q, state or None) if q.strip() and ready() else None
    return _render(request, "who.html", q=q.strip(), state=state, res=res, groups=GROUPS, not_searched=NOT_SEARCHED,
                   PER_GROUP=PER_GROUP, index_ready=ready())


def _one_person(anchor: int) -> tuple[dict | None, list[dict]]:
    with db.conn() as c:
        a = c.execute(f"SELECT {COLS} FROM person_index WHERE id = %s", (anchor,)).fetchone()
    if not a:
        return None, []
    variants = first_variants(a["first"])
    rows, _ = fetch(a["sk"], list(variants))
    rows = [r for r in rows if (r["first"] == a["first"] or r["first"] in variants or len(r["first"] or "") == 1)]
    lasts = list(dict.fromkeys([a["last"]] + [r["last"] for r in rows]))[:6]
    rows = rows + fec_rows(a["first"], lasts, variants)[0]
    decorate(rows, a["first"], a["last"], variants)
    for g in group_rows(rows):
        if any(r["id"] == anchor for r in g):
            return a, g
    decorate([a], a["first"], a["last"], variants)      # not among the fetched rows: still needs its group and label
    return a, [a]


@router.get("/who/person/{anchor}", response_class=HTMLResponse)
def who_person(request: Request, anchor: int):
    a, rows = _one_person(anchor)
    if not a:
        return RedirectResponse("/who", status_code=302)
    cards = person_cards(rows)
    card = cards[0] if cards else None
    q = (a["first"] + " " + a["last"]).title()
    from app import person_links
    also = person_links.for_records([r["id"] for r in rows])
    return _render(request, "who_person.html", card=card, groups=GROUPS, q=q, pname=card["name"] if card else q, also=also)


@router.get("/who/company", response_class=HTMLResponse)
def who_company(request: Request, key: str = Query("", max_length=120)):
    key = key.strip()
    data = company(key) if key else None
    return _render(request, "who_company.html", key=key, data=data)


def company(key: str) -> dict | None:
    with db.conn(timeout=TIMEOUT_MS) as c:
        rows = c.execute(f"SELECT {COLS} FROM person_index WHERE org_key = %s ORDER BY rank DESC, coalesce(y2,y1) DESC NULLS LAST LIMIT 400", (key,)).fetchall()
        if not rows:
            return None
        addrs = list({r["addr_key"] for r in rows if r.get("addr_key")})[:5]
        neighbors = []
        if addrs:
            neighbors = c.execute("""SELECT org_key, max(org) AS org, count(*) AS n_people, min(addr_key) AS addr_key FROM person_index
                                     WHERE addr_key = ANY(%s) AND org_key IS NOT NULL AND org_key <> %s
                                     GROUP BY org_key ORDER BY count(*) DESC LIMIT 30""", (addrs, key)).fetchall()
        same_id = []
        ein = None
        if re.fullmatch(r"\d{9}", key):
            ein = key
        elif ":" in key:
            st, eid = key.split(":", 1)
            try:
                e = c.execute("SELECT ein FROM biz_entities WHERE state = %s AND entity_id = %s", (st, eid)).fetchone()
            except Exception:  # noqa: BLE001
                e = None
            if e and e.get("ein"):
                ein = e["ein"]
        org_url = None
        if ein:
            try:
                if c.execute("SELECT 1 FROM organizations WHERE ein = %s LIMIT 1", (ein,)).fetchone():
                    org_url = f"/org/{ein}"
                same_id = c.execute("""SELECT state || ':' || entity_id AS org_key, name, status, entity_type, city, addr_state
                                       FROM biz_entities WHERE ein = %s AND NOT (state || ':' || entity_id = %s) LIMIT 25""",
                                    (ein, key)).fetchall()
            except Exception:  # noqa: BLE001
                pass
    for r in rows:
        r["group"], r["type"] = SRC.get(r["src"], ("other", r["src"]))
        r["years"] = yrs(r)
        r["url"] = src_url(r)
        r["curl"] = None
    name = next((r["org"] for r in rows if r.get("org")), key)
    by_person = defaultdict(list)
    for r in rows:
        by_person[(r["first"], r["last"])].append(r)
    people = sorted(by_person.values(), key=lambda g: (-len(g), g[0]["name"]))
    return {"key": key, "name": name, "rows": rows, "people": people, "neighbors": neighbors, "ein": ein,
            "same_id": same_id, "org_url": org_url,
            "source_url": src_url({"src": "sos", "ref": key.replace(":", "|")}) if ":" in key else (f"/uk/company/{key}" if re.fullmatch(r"[A-Z0-9]{6,8}", key) else None)}


# ---- the line on the normal search page ------------------------------------------------------------------------------

_NOT_A_PERSON = re.compile(r"\b(inc|llc|corp|company|foundation|fund|trust|bank|university|college|school|church|association|"
                           r"society|institute|center|centre|hospital|group|partners|holdings|capital|ventures|ltd|lp|llp|"
                           r"department|county|city|state|united|national|american|international)\b", re.I)


def looks_like_person(q: str) -> bool:
    toks = (q or "").split()
    return 2 <= len(toks) <= 4 and not any(ch.isdigit() for ch in q) and not _NOT_A_PERSON.search(q)


@ttl_lru()
def summary(q: str, state: str | None = None) -> dict | None:
    """For the normal search page: records beyond the 990s that name this person, by type. None when the query does
    not read as a person's name or nothing else names them."""
    if not looks_like_person(q) or not ready():
        return None
    try:
        p = parse(q)
        if not p or not p[0] or len(p[1]) < 2:
            return None
        qf, ql, _qm, sk = p
        variants = first_variants(qf)
        rows, capped = fetch(sk, list(variants), state, cap=1500)
        lasts = list(dict.fromkeys([ql] + [r["last"] for r in rows]))[:6]
        rows = rows + fec_rows(qf, lasts, variants, timeout_ms=2500)[0]
        decorate(rows, qf, ql, variants)
        rows = [r for r in rows if r["tier"] <= 4]
    except Exception:  # noqa: BLE001 - an extra on the results page; never fail a search
        return None
    if not rows:
        return None
    cards = person_cards(rows)
    by = Counter(r["group"] for r in rows)
    top = [r for r in sorted(rows, key=lambda r: (r["tier"], -(r.get("rank") or 0)))][:6]
    return {"total": len(rows), "capped": capped, "people": len(cards), "by_group": [(k, l, by[k]) for k, l in GROUPS if by.get(k)],
            "top": top, "url": "/who?q=" + quote(q) + (("&state=" + state) if state else ""), "exact": sum(1 for r in rows if r["tier"] == 1)}
