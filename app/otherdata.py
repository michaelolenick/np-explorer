"""Main search over every dataset that has a name in xref_names (owner, 2026-12-20: "the sole purpose of FURP is SEARCH").

xref_names holds one row per record of ~40 datasets (FCC licensees, FDA device firms, FDIC banks, EPA defendants, FERC parties, SAM
entities, SBIR firms, Form 5500 sponsors, lobbying clients, FEC committees, nursing homes...). The search matches the name core exactly
or by prefix (btree range, milliseconds), shows up to PER rows per dataset, and links through the same url builders as "Also on this site".
Kinds that the main search already shows in their own blocks are skipped."""
from __future__ import annotations

from app import db
from app.xlinks import SOURCES

SHOWN_ELSEWHERE = {"org", "person", "contractor", "formd", "adv", "sec", "ipo_company", "tm_owner", "pat_assignee", "college", "biz", "gleif",
                   "formd_party", "formd_offering", "adv_person", "adv_fund", "pat_inventor"}
PER = 5


def search(q: str, limit_kinds: int = 40) -> list[dict]:
    """[{label, hits: [{name, url, kind, record, state}], more_url}] ordered by dataset label."""
    try:
        from loader.recalls import core
        c = core(q or "")
    except Exception:
        return []
    tariff = []
    try:
        from app import tariffs
        hits = tariffs.search(q)
        if hits:
            tariff = [{"label": "U.S. tariff schedule", "hits": hits}]
    except Exception:
        import logging; logging.getLogger(__name__).exception("tariff search failed")
    if len(c) < 4:
        return tariff
    try:
        with db.conn() as conn:
            rows = conn.execute("""SELECT kind, key, name, state, (core = %(c)s) AS exact FROM xref_names
                                   WHERE core >= %(c)s AND core < %(hi)s AND kind <> ALL(%(skip)s)
                                   ORDER BY (core = %(c)s) DESC, length(core) LIMIT 400""",
                                {"c": c, "hi": c + "~", "skip": sorted(SHOWN_ELSEWHERE)}).fetchall()
    except Exception:
        import logging; logging.getLogger(__name__).exception("otherdata search failed")
        return []
    groups: dict[str, dict] = {}
    for r in rows:
        src = SOURCES.get(r["kind"])
        if not src:
            continue
        g = groups.setdefault(src[0], {"label": src[0], "hits": [], "seen": set()})
        if len(g["hits"]) >= PER or r["key"] in g["seen"]:
            continue
        g["seen"].add(r["key"])
        try:
            url = src[2](r["key"])
        except Exception:
            continue
        g["hits"].append({"name": r["name"], "url": url, "record": src[1], "state": r["state"], "exact": r["exact"]})
    out = [{"label": g["label"], "hits": g["hits"]} for g in groups.values() if g["hits"]]
    out.sort(key=lambda g: (not any(h["exact"] for h in g["hits"]), g["label"]))
    return (tariff + out)[:limit_kinds]
