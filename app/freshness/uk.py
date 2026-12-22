"""UK insights: Charity Commission and Companies House.

charity   The Commission has no open per-charity API (its API needs a subscription key we don't have). It republishes
          the whole register daily as extract files, so this is a publisher release check: the ETag of each extract on
          the Commission's server must be the one our tables were loaded from. On top of that, the charity must still
          be registered and have no annual return for a later year than the row used.
company   Companies House is asked about each company (REST API). The row is held unless the register's status now is
          the one the row shows. At most CH_MAX requests per five minutes from here: the officers fetcher
          (loader/uk_officers.py) shares the key and uses up to 575 of the 600 allowed.
snapshot  For counts over the whole company register: the file named on the Companies House download page must be the
          one we loaded.

cols: {"charity": column of registration numbers, "fin_end": optional column, the financial year end the row used}
      {"company": column of company numbers, "status": column with the status shown, in the snapshot's words}
      {"snapshot": True}
      Any mix; a row must clear all that are named. Anything that can't be asked holds the row.
"""

from __future__ import annotations

import collections
import logging
import time

from app import db
from app.freshness import as_date
from loader import fetch, uk_charities, uk_companies, uk_officers

log = logging.getLogger("np.freshness.uk")

CH_MAX, CH_WINDOW = 25, 300.0
CH_RETRY = (20, 40, 80, 160)      # seconds after a 429: the fetcher can fill the window, which resets within five minutes
TTL = 3600.0
EXTRACTS = {"charity": "charity", "return_history": "charity_annual_return_history",
            "parta": "charity_annual_return_parta", "partb": "charity_annual_return_partb"}

_sleep = time.sleep
_calls: collections.deque = collections.deque()
_cache: dict = {}


def _cached(key, make):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    value = make()
    _cache[key] = (time.time(), value)
    return value


# --- Charity Commission ------------------------------------------------------------------------------------------

def _loaded_etags() -> dict[str, str]:
    with db.conn() as conn:
        rows = conn.execute("SELECT key, etag FROM uk.meta WHERE key LIKE 'table:%%'").fetchall()
    return {r["key"][6:]: (r["etag"] or "") for r in rows}


def _charity_release() -> str | None:
    def ask():
        loaded = _loaded_etags()
        for table, extract in EXTRACTS.items():
            now = (fetch.head(uk_charities.BASE.format(extract)).get("etag") or "").strip('"')
            if not now:
                return f"Charity Commission: could not read the current {extract} extract"
            if now != loaded.get(table, "").strip('"'):
                return f"Charity Commission has published a newer {extract} extract than the one loaded"
        return None
    return _cached("charity-release", ask)


def _charities(regs: list[int]) -> dict[int, dict]:
    with db.conn(timeout="60s") as conn:
        rows = conn.execute("""SELECT c.reg_number, c.status, max(h.fin_end) AS last_end
                               FROM uk.charity_main c
                               LEFT JOIN uk.return_history h ON h.organisation_number = c.organisation_number
                                    AND (h.ar_received IS NOT NULL OR h.accounts_received IS NOT NULL)   -- filed, not just due
                               WHERE c.reg_number = ANY(%s) GROUP BY c.reg_number, c.status""", (regs,)).fetchall()
    return {r["reg_number"]: r for r in rows}


def _check_charities(rows: list[dict], cols: dict) -> list[str | None]:
    release = _charity_release()
    if release:
        return [release] * len(rows)
    regs = [int(r[cols["charity"]]) if r.get(cols["charity"]) else None for r in rows]
    known = _charities(sorted({x for x in regs if x}))
    out = []
    for r, reg in zip(rows, regs):
        c, reason = known.get(reg), None
        if not c:
            reason = "charity not found in the register"
        elif not (c["status"] or "").lower().startswith("registered"):
            reason = f"charity {reg} is no longer registered"
        elif "fin_end" in cols:
            end, last = as_date(r.get(cols["fin_end"])), as_date(c["last_end"])
            if not end:
                reason = f"charity {reg}: no financial year end to compare"
            elif last and last > end:
                reason = f"charity {reg} has filed a return for a later year (to {last})"
        out.append(reason)
    return out


# --- Companies House ---------------------------------------------------------------------------------------------

def expected_status(snapshot: str | None) -> tuple[str, str | None] | None:
    """The API's (company_status, company_status_detail) that means what the snapshot's words say; None: unknown."""
    s = (snapshot or "").strip().lower()
    if s == "active":
        return "active", None
    if s == "active - proposal to strike off":
        return "active", "active-proposal-to-strike-off"
    if s == "liquidation":
        return "liquidation", None
    if s.startswith("in administration") or s == "administration order":
        return "administration", None
    if s == "voluntary arrangement":
        return "voluntary-arrangement", None
    if s in ("receivership", "administrative receiver", "live but receiver manager on at least one charge"):
        return "receivership", None
    return None


def _wait_for_slot() -> None:
    while True:
        now = time.time()
        while _calls and _calls[0] <= now - CH_WINDOW:
            _calls.popleft()
        if len(_calls) < CH_MAX:
            _calls.append(now)
            return
        _sleep(max(_calls[0] + CH_WINDOW - now, 0.1))


def _company(number: str) -> dict | None:
    def ask():
        key = uk_officers._key()
        if not key:
            raise RuntimeError("no Companies House key")
        for delay in (*CH_RETRY, None):
            _wait_for_slot()
            try:
                r = fetch.get(f"{uk_officers.API}/company/{number}", auth=(key, ""), crawl=False, interactive=True, timeout=30)
                break
            except fetch.FetchError as e:
                if delay is None or "429" not in str(e):
                    raise
                _sleep(delay)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise IOError(f"HTTP {r.status_code}")
        return r.json()
    return _cached(("company", number), ask)


def _check_companies(rows: list[dict], cols: dict) -> list[str | None]:
    out = []
    for r in rows:
        number, shown = r.get(cols["company"]), r.get(cols.get("status", ""))
        if not number:
            out.append("no company number to check with Companies House")
            continue
        try:
            js = _company(str(number).strip().upper().zfill(8))
        except Exception as e:  # noqa: BLE001 - can't check: this row is held
            log.warning("Companies House %s: %s", number, uk_officers.scrub(e))
            out.append(f"Companies House could not be asked about {number} ({type(e).__name__})")
            continue
        if js is None:
            out.append(f"Companies House no longer lists company {number}")
            continue
        now = (js.get("company_status"), js.get("company_status_detail"))
        if "status" not in cols:
            out.append(None if now[0] == "active" else f"company {number} is now {now[0]}")
            continue
        want = expected_status(shown)
        if not want:
            out.append(f"company {number}: status {shown!r} can't be compared with the register")
        elif now[0] != want[0] or (want[0] == "active" and (now[1] == "active-proposal-to-strike-off") != bool(want[1])):
            out.append(f"company {number}: Companies House now says {now[0]} {now[1] or ''}".strip() + f", not {shown}")
        else:
            out.append(None)
    return out


def _loaded_snapshot() -> str | None:
    with db.conn() as conn:
        r = conn.execute("SELECT name FROM uk_companies.meta WHERE key = 'table:company'").fetchone()
    return r["name"] if r else None


def _snapshot_release() -> str | None:
    def ask():
        r = fetch.get(uk_companies.PAGE_BASIC, crawl=False, timeout=60)
        if r.status_code != 200:
            return f"Companies House download page: HTTP {r.status_code}"
        import re
        names = re.findall(r'href="(BasicCompanyDataAsOneFile-\d{4}-\d\d-\d\d\.zip)"', r.text)
        if not names:
            return "Companies House download page names no company data file"
        if max(names) != _loaded_snapshot():
            return f"Companies House has published a newer company data file ({max(names)}) than the one loaded"
        return None
    return _cached("snapshot-release", ask)


def check(rows: list[dict], cols: dict) -> list[str | None]:
    out: list[str | None] = [None] * len(rows)
    parts = []
    if "snapshot" in cols:
        parts.append(lambda: [_snapshot_release()] * len(rows))
    if "charity" in cols:
        parts.append(lambda: _check_charities(rows, cols))
    if "company" in cols:
        parts.append(lambda: _check_companies(rows, cols))
    if not parts:
        return ["no UK check named for this row"] * len(rows)
    for part in parts:
        out = [a or b for a, b in zip(out, part())]
    return out
