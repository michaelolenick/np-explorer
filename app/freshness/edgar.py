"""SEC EDGAR filings: a row passes only when EDGAR shows no newer or amending filing that the row does not reflect.

Every request goes through loader.fetch.get (declared User-Agent, SEC fair access) and is remembered for an hour, so
one run asks for each company once. Anything that cannot be read, found or matched holds the row.

One company per row:
  cols = {"cik": column, "forms": [...]}
    "filed"      column with the date of the filing the row comes from (default "filed")
    "accession"  column with that filing's accession number: anything of `forms` accepted after it holds the row.
                 Without it EDGAR must show exactly one filing of `forms` on the filed date
    "through"    True: the row reflects every filing up to the filed date (a total, a count), so only later dates hold
    "period"     column with a period end date: a later filing whose report date is after it is about something else
    "loaded"     "form4": a later original (not /A) we have already loaded is in the figure, so it does not hold
A later RW (withdrawal of a registration) holds only a row read from a registration statement or prospectus.
Several companies per row:
  cols = {"pairs": column, "forms": [...]}   each value [[cik, filed], ...] or [[cik, filed, accession], ...];
    "through" as above; "address": column = the street EDGAR must still list for every one of them
A second filing whose date we do not hold (executive pay comes from a proxy statement):
  "second": {"accession": column, "forms": [...], "what": "pay", "first": "Form 10-K (loss)"}
    EDGAR supplies its form and date; row["filed"] becomes the older of the two and row["source"] names both.
Totals and rankings over very many filers:
  cols = {"current": "ipo" | "formd"}   holds every row unless every filing of the dataset in EDGAR's daily index,
    from a week before the newest one we loaded to the latest index published, is loaded.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import time

from app import db
from app.freshness import as_date
from loader import fetch

log = logging.getLogger("np.freshness.edgar")

SUBMISSIONS = "https://data.sec.gov/submissions/"
DAILY = "https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/"
TTL = 3600                      # one run: an answer older than this is asked for again
INDEX_MAX_AGE_DAYS = 5          # a daily index that stops earlier than this cannot vouch for anything
MAX_LAG_DAYS = 100              # loaded data further behind than this is stale without asking

# What a current-mode dataset keeps: the forms the loader loads; `registrants` = forms it keeps only for companies it
# already has (loader/s1.py), so another company's 424B4 is not "missing".
DATASETS = {
    "ipo": {"table": "ipo_filings", "date": "filed", "forms": {"S-1", "S-1/A", "F-1", "F-1/A"},
            "registrants": {"424B4", "424B1", "EFFECT", "S-1MEF", "F-1MEF", "RW"}},
    "formd": {"table": "sec_formd", "date": "filing_date", "forms": {"D", "D/A"}, "registrants": set()},
}

LOADED = {"form4": "sec_insider_filings"}
_cache: dict[str, tuple[float, object]] = {}


class CannotCheck(Exception):
    pass


def clear() -> None:
    _cache.clear()


def _today() -> dt.date:
    return dt.date.today()


def _cached(key: str, make):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        val = hit[1]
    else:
        try:
            val = make()
        except Exception as e:  # noqa: BLE001 - remembered too: a source that fails is not hammered
            log.warning("edgar: %s: %s", key, e)
            val = e if isinstance(e, CannotCheck) else CannotCheck(f"{type(e).__name__}")
        _cache[key] = (time.time(), val)
    if isinstance(val, Exception):
        raise CannotCheck(str(val))
    return val


def _get(url: str):
    r = fetch.get(url, crawl=False, timeout=60)
    if r.status_code != 200:
        raise CannotCheck(f"HTTP {r.status_code}")
    return r


# ---------------------------------------------------------------- one company
def _filings(block: dict) -> list[dict]:
    n = len(block["accessionNumber"])
    report, accepted = block.get("reportDate") or [""] * n, block.get("acceptanceDateTime") or [""] * n
    return [{"accession": block["accessionNumber"][i], "filed": as_date(block["filingDate"][i]), "form": block["form"][i],
             "period": as_date(report[i]), "accepted": accepted[i] or ""} for i in range(n)]


def _cik10(cik) -> str:
    s = str(cik or "").strip()
    if not s.isdigit() or not int(s):
        raise CannotCheck("no SEC company number")
    return s.zfill(10)


def _company(cik) -> dict:
    c = _cik10(cik)

    def make():
        data = _get(f"{SUBMISSIONS}CIK{c}.json").json()
        rows = _filings(data["filings"]["recent"])
        if not rows:
            raise CannotCheck("EDGAR lists no filings")
        return {"rows": rows, "older": list(data["filings"].get("files") or []), "addresses": data.get("addresses") or {}}
    return _cached(f"company {c}", make)


def _history(cik, since: dt.date) -> list[dict]:
    """Every filing dated `since` or later (and the recent ones): EDGAR moves a busy filer's older ones to extra files."""
    co = _company(cik)
    rows = list(co["rows"])
    if min(r["filed"] for r in rows) >= since:
        for f in co["older"]:
            if (as_date(f.get("filingTo")) or since) >= since:
                name = f["name"]
                rows += _cached(f"older {name}", lambda: _filings(_get(SUBMISSIONS + name).json()))
    return rows


def _is_loaded(table: str, accession: str) -> bool:
    return bool(_query(f"SELECT 1 FROM {table} WHERE accession = %s LIMIT 1", (accession,)))


def _newer(cik, filed, forms, accession=None, through=False, period=None, loaded=None) -> str | None:
    """Why the company's row dated `filed` is held, or None."""
    d = as_date(filed)
    if not d:
        return "no filing date to compare with EDGAR"
    forms = set(forms)
    rows = _history(cik, d)
    if accession:
        own = next((r for r in rows if r["accession"] == accession), None)
        if not own:
            return f"EDGAR does not list filing {accession} for company {cik}"
        after = lambda r: r["accession"] != accession and (r["filed"], r["accepted"]) > (own["filed"], own["accepted"])  # noqa: E731
        if not own["form"].startswith(("S-", "F-", "424")):
            forms = forms - {"RW"}
    else:
        same = [r for r in rows if r["filed"] == d and r["form"] in forms]
        if not same:
            return f"EDGAR shows no {'/'.join(sorted(forms))} filing by company {cik} on {d}"
        if len(same) > 1 and not through:
            return f"company {cik} made {len(same)} such filings on {d}; cannot tell which this figure reflects"
        after = lambda r: r["filed"] > d  # noqa: E731
    newer = [r for r in rows if r["form"] in forms and after(r)
             and not (period and r["period"] and r["period"] > period and not r["form"].endswith("/A"))
             and not (loaded and not r["form"].endswith("/A") and _is_loaded(LOADED[loaded], r["accession"]))]
    if not newer:
        return None
    n = max(newer, key=lambda r: (r["filed"], r["accepted"]))
    return f"company {cik} filed a newer {n['form']} on {n['filed']} ({n['accession']}); this figure is from {d}"


def _street(cik) -> set[str]:
    out = set()
    for a in _company(cik)["addresses"].values():
        s = ", ".join(x for x in ((a or {}).get("street1"), (a or {}).get("street2")) if x)
        if s:
            out.add(" ".join(s.upper().split()))
    return out


def _second(row: dict, cols: dict, spec: dict) -> str | None:
    cik, acc = row.get(cols["cik"]), row.get(spec["accession"])
    own = next((r for r in _history(cik, dt.date(_today().year - 3, 1, 1)) if r["accession"] == acc), None)
    if not own:
        return f"EDGAR does not list filing {acc} for company {cik}, so its date is unknown"
    reason = _newer(cik, own["filed"], spec["forms"], accession=acc)
    first = as_date(row.get(cols.get("filed", "filed")))
    if not reason and first:
        row["source"] = (f"SEC Form {own['form']} ({spec['what']}, filed {_day(own['filed'])}) and {spec['first']} "
                         f"(filed {_day(first)}), the older")
        row["filed"] = min(first, own["filed"]).isoformat()
    return reason


def _day(d: dt.date) -> str:
    return f"{d:%B} {d.day}, {d.year}"


def _row(row: dict, cols: dict) -> str | None:
    forms = cols["forms"]
    if "pairs" in cols:
        members = row.get(cols["pairs"])
        if not members:
            return "no list of the filings behind this figure"
        for m in members:
            reason = _newer(m[0], m[1], forms, accession=m[2] if len(m) > 2 else None, through=cols.get("through", False))
            if reason:
                return reason
            if "address" in cols and " ".join(str(row.get(cols["address"]) or "").upper().split()) not in _street(m[0]):
                return f"EDGAR no longer lists this address for company {m[0]}"
        return None
    period = None
    if "period" in cols:
        period = as_date(row.get(cols["period"]))
        if not period:
            return "no period date to compare with EDGAR"
    reason = _newer(row.get(cols["cik"]), row.get(cols.get("filed", "filed")), forms,
                    accession=row.get(cols["accession"]) if "accession" in cols else None,
                    through=cols.get("through", False), period=period, loaded=cols.get("loaded"))
    if "accession" in cols and not row.get(cols["accession"]):
        reason = "no accession number to find on EDGAR"
    if not reason and "second" in cols:
        reason = _second(row, cols, cols["second"])
    return reason


# ---------------------------------------------------------------- is what we loaded current?
def _query(sql: str, params=()) -> list:
    with db.conn() as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _loaded_through(ds: dict) -> dt.date | None:
    return _query(f"SELECT max({ds['date']}) AS d FROM {ds['table']}")[0]["d"]


def _not_loaded(ds: dict, entries: list[tuple[str, str, str]], day: dt.date) -> list[tuple[str, str, str]]:
    """Of (form, cik, accession) index entries, those the dataset should hold and does not."""
    if not entries:
        return []
    have = {r["accession"] for r in _query(f"SELECT accession FROM {ds['table']} WHERE accession = ANY(%s)",
                                           ([e[2] for e in entries],))}
    out = [e for e in entries if e[2] not in have]
    extra = [e[1] for e in out if e[0] in ds["registrants"]]
    # loader/s1.py keeps these only up to two years (EXTRA_WINDOW) after the company's last S-1 or F-1
    ours = {r["cik"] for r in _query("SELECT cik FROM ipo_companies WHERE cik = ANY(%s) AND last_filed >= %s",
                                     (extra, day - dt.timedelta(days=730)))} if extra else set()
    return [e for e in out if e[0] in ds["forms"] or e[1] in ours]


_LINE = re.compile(r"^(\S.*?)\s{2,}.*?\s(\d+)\s+(?:\d{8}|\d{4}-\d\d-\d\d)\s+edgar/data/\d+/(\d{10}-\d\d-\d{6})\.txt\s*$")


def _index_days(y: int, q: int) -> list[dt.date]:
    def make():
        items = _get(DAILY.format(y=y, q=q) + "index.json").json()["directory"]["item"]
        found = (re.fullmatch(r"form\.(\d{8})\.idx", i["name"]) for i in items)
        return sorted(dt.datetime.strptime(m.group(1), "%Y%m%d").date() for m in found if m)
    return _cached(f"days {y}q{q}", make)


def _index(day: dt.date) -> list[tuple[str, str, str]]:
    def make():
        text = _get(DAILY.format(y=day.year, q=(day.month - 1) // 3 + 1) + f"form.{day:%Y%m%d}.idx").content.decode("latin-1")
        out = [(m.group(1), str(int(m.group(2))), m.group(3)) for m in map(_LINE.match, text.splitlines()) if m]
        if not out:
            raise CannotCheck(f"unreadable daily index for {day}")
        return out
    return _cached(f"index {day}", make)


def _current(name: str) -> str | None:
    def make():
        ds = DATASETS[name]
        through = _loaded_through(ds)
        if not through:
            return f"no {name} data loaded"
        today = _today()
        if (today - through).days > MAX_LAG_DAYS:
            return f"loaded {name} filings stop at {through}; EDGAR has newer ones"
        start = through - dt.timedelta(days=7)
        quarters, d = [], start
        while d <= today:
            key = (d.year, (d.month - 1) // 3 + 1)
            if key not in quarters:
                quarters.append(key)
            d += dt.timedelta(days=1)
        days = [x for y, q in quarters for x in _index_days(y, q) if start <= x <= today]
        if not days or (today - max(days)).days > INDEX_MAX_AGE_DAYS:
            return "could not check EDGAR's daily index: no recent day is listed"
        wanted = ds["forms"] | ds["registrants"]
        for day in days:
            missing = _not_loaded(ds, [e for e in _index(day) if e[0] in wanted], day)
            if missing:
                return (f"loaded {name} filings stop at {through}: EDGAR's {day} index has {len(missing)} "
                        f"not loaded (first {missing[0][2]})")
        return ""
    return _cached(f"current {name}", make) or None


def check(rows: list[dict], cols: dict) -> list[str | None]:
    if "current" in cols:
        try:
            reason = _current(cols["current"])
        except Exception as e:  # noqa: BLE001
            reason = f"could not check EDGAR's daily index ({e})"
        return [reason] * len(rows)
    out = []
    for row in rows:
        try:
            out.append(_row(row, cols))
        except Exception as e:  # noqa: BLE001 - "can't check" holds this row
            out.append(f"could not check EDGAR ({e if isinstance(e, CannotCheck) else type(e).__name__})")
    return out
