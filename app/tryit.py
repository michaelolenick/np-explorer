"""Things to try (owner, 2026-11-28): the front page shows three plain-English examples a day, a different three each
day, mixed across ALL the data FURP holds (app/tryit_data.py). Every night each example is run the way a visitor's
search would run; only the ones that return something are shown. No model call happens on a page view."""

from __future__ import annotations

import datetime as dt
import logging
import random
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote_plus

from app import db

log = logging.getLogger("np.tryit")

PER_DAY = 3
ABOUT_RX = re.compile(r"^(?:please\s+)?(?:tell me (?:about|more about)|what(?:'s| is| do you know about)|who is|info(?:rmation)? (?:on|about)|"
                      r"overview of|profile of|learn about|give me (?:an? )?(?:overview|profile) of)\s+(?:the\s+)?(.+?)\s*[?.!]*$", re.I)


def about_entity(q: str) -> str | None:
    """"Tell me about Walmart" -> "Walmart"; None when q is not that phrasing."""
    m = ABOUT_RX.match((q or "").strip())
    return m.group(1).strip() if m and 1 <= len(m.group(1).split()) <= 6 else None


def check(q: str) -> tuple[bool, str]:
    """(shown?, how): does this question return something when typed?"""
    from app import company_route, ideas
    ent = about_entity(q)
    try:
        res = company_route.resolve(ent or q)
        if res and (res.get("go") or res.get("choose")):
            return True, "company"
        if ent:
            from app import queries
            if queries.search_orgs(ent, limit=1):
                return True, "organization"
        intent, why = ideas.typed_intent(q)
        if intent and ideas.works(intent):
            return True, intent.get("intent") or "search"
        return False, why or "no results"
    except Exception as e:  # noqa: BLE001 - one bad example never stops the night
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def refresh(status=log.info) -> int:
    """Check every example; store the result. Returns how many can be shown."""
    from app.tryit_data import EXAMPLES
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda e: (e, check(e[1])), EXAMPLES))
    with db.conn() as conn:
        with conn.transaction():
            for (cat, q), (ok, how) in results:
                conn.execute("""INSERT INTO try_examples (q, category, ok, how, checked) VALUES (%s, %s, %s, %s, now())
                                ON CONFLICT (q) DO UPDATE SET category = excluded.category, ok = excluded.ok,
                                  how = excluded.how, checked = excluded.checked""", (q, cat, ok, how))
            conn.execute("DELETE FROM try_examples WHERE NOT (q = ANY(%s))", ([e[1] for e in EXAMPLES],))
    good = sum(1 for _, (ok, _) in results if ok)
    for (cat, q), (ok, how) in results:
        status(f"{'ok  ' if ok else 'FAIL'} {cat}: {q} ({how})")
    status(f"tryit: {good} of {len(results)} examples work")
    from app import homesnap
    homesnap.mark_dirty()          # the front page shows the day's three: rebuild its snapshot (app/homesnap.py)
    return good


def _rotation(rows: list[dict]) -> list[str]:
    """Questions in one fixed order with the categories interleaved, so three in a row are three different topics."""
    by: dict[str, list] = {}
    for r in sorted(rows, key=lambda r: r["q"]):
        by.setdefault(r["category"], []).append(r["q"])
    rnd = random.Random(20261128)
    cats = sorted(by)
    rnd.shuffle(cats)
    for v in by.values():
        rnd.shuffle(v)
    out: list[str] = []
    while any(by.values()):
        for c in cats:
            if by[c]:
                out.append(by[c].pop(0))
    return out


def today(day: dt.date | None = None) -> list[dict]:
    """The day's three: [{q, url}]. The same for everyone on a given day; a different three tomorrow, and every
    working example comes round before one repeats."""
    from app.ideas import pool_date
    day = day or pool_date()
    try:
        with db.conn() as conn:
            rows = conn.execute("SELECT q, category FROM try_examples WHERE ok").fetchall()
    except Exception:  # noqa: BLE001 - no table yet
        rows = []
    if len(rows) < PER_DAY:
        return []
    order = _rotation(rows)
    start = (day.toordinal() * PER_DAY) % len(order)
    qs = [order[(start + k) % len(order)] for k in range(PER_DAY)]
    return [{"q": q, "url": "/search?q=" + quote_plus(q)} for q in qs]


if __name__ == "__main__":
    import sys
    db.pool.open(wait=True)
    if sys.argv[1:] == ["refresh"]:
        print(f"{refresh(print)} work", flush=True)
    elif sys.argv[1:] == ["today"]:
        for t in today():
            print(t["q"])
