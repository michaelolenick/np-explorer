"""Numbers on the front page (Ella's design, 2026-12-22): counted by a job, stored in site_counts under 'home', read
from there by the page. A number that is not stored is left out; none is typed in by hand.

    python -m app.homecounts            # count and store
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import quote

from app import db
from app.config import ROOT

log = logging.getLogger("np.homecounts")
_mem: dict = {"at": 0.0, "value": {}}

# NTEE broad groups (ntee_counts), largest first on the page.
NONPROFIT_NAMES = {"V": "Human services", "VII": "Public & societal benefit", "VIII": "Religion", "II": "Education",
                   "I": "Arts, culture & humanities", "IV": "Health", "IX": "Mutual & membership",
                   "III": "Environment & animals", "VI": "International affairs"}


def sources_listed() -> int:
    """The public-record sources in the list on /data."""
    html = (ROOT / "templates" / "data.html").read_text()
    block = html.split("<h2>Sources</h2>", 1)[1].split("<h2>", 1)[0]
    return len(re.findall(r"<li[ >]", block))


def _rows(conn, table: str) -> int:
    return conn.execute("SELECT greatest(reltuples, 0)::bigint AS n FROM pg_class WHERE oid = %s::regclass", (table,)).fetchone()["n"]


def count() -> dict:
    from app import categories
    out: dict = {"sources": sources_listed()}

    def part(name, fn):
        try:
            with db.conn(timeout="300s") as conn:
                out[name] = fn(conn)
        except Exception:  # noqa: BLE001 - that number is left off the page
            log.warning("home count %s failed", name, exc_info=True)

    part("nonprofits", lambda c: c.execute("SELECT count(*) AS n FROM organizations").fetchone()["n"])
    part("ntee", lambda c: [[NONPROFIT_NAMES[r["code"]], f"/categories/broad/{r['code']}", r["orgs"]] for r in c.execute(
        "SELECT code, orgs FROM ntee_counts WHERE view = 'ntee' AND level = 'broad' AND code = ANY(%s) ORDER BY orgs DESC",
        (list(NONPROFIT_NAMES),)).fetchall()])
    try:
        t = categories.formd_tree()
        groups = {g["code"]: g for g in t["groups"]}
        funds = {f["code"]: f for f in t["funds"]}
        rows = []

        def group(label, code):
            if code in groups:
                rows.append([label, "/categories/formd/" + quote(code), groups[code]["filed"]])

        for code, label in (("venture", "Venture capital funds"), ("private_equity", "Private equity funds"), ("hedge", "Hedge funds")):
            if code in funds:
                rows.append([label, f"/categories/formd/fund/{code}", funds[code]["filed"]])
        for g in groups.values():
            for ind in g["children"]:
                if ind["name"] in ("Pooled Investment Fund", "Restaurants"):
                    rows.append([{"Pooled Investment Fund": "Pooled investment funds"}.get(ind["name"], ind["name"]),
                                 "/categories/formd/" + "/".join(quote(p) for p in (g["code"], ind["name"])), ind["filed"]])
        for label, code in (("Real estate", "Real Estate"), ("Technology", "Technology"), ("Health care & biotech", "Health Care"), ("Energy", "Energy")):
            group(label, code)
        out["formd"] = sorted(rows, key=lambda r: -r[2])
        out["formd_total"] = t["filed_total"]
    except Exception:  # noqa: BLE001
        log.warning("home count formd failed", exc_info=True)
    part("payroll", lambda c: _rows(c, "unipay.public_payroll_records"))
    part("top_paid", lambda c: c.execute("SELECT n_rows AS n FROM board_meta WHERE slug = 'top-paid'").fetchone()["n"])
    part("uk_companies", lambda c: _rows(c, "uk_companies.company"))
    part("uk_charities", lambda c: _rows(c, "uk.charity_main"))
    part("articles", lambda c: _rows(c, "gdelt.articles"))
    part("in_news", lambda c: _rows(c, "gdelt.entity_news"))
    return out


def refresh() -> dict:
    data = count()
    with db.conn() as conn:
        conn.execute("""INSERT INTO site_counts (key, rows, tables, detail, at) VALUES ('home', 0, 0, %s::jsonb, now())
                        ON CONFLICT (key) DO UPDATE SET detail = excluded.detail, at = now()""", (json.dumps(data),))
    _mem.update(at=0.0)
    return data


def get() -> dict:
    """The stored numbers ({} if none yet). Never raises; held in the process for ten minutes."""
    if time.time() - _mem["at"] > 600:
        try:
            with db.conn() as conn:
                r = conn.execute("SELECT detail, at FROM site_counts WHERE key = 'home'").fetchone()
            _mem.update(at=time.time(), value={**r["detail"], "at": f"{r['at']:%B} {r['at'].day}, {r['at'].year}"} if r else {})
        except Exception:  # noqa: BLE001
            log.warning("home counts unavailable", exc_info=True)
    return _mem["value"]


if __name__ == "__main__":
    db.pool.open(wait=True)
    print(json.dumps(refresh())[:2000])
