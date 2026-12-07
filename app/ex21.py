"""SEC Exhibit 21 (subsidiaries of public companies), read from each filer's latest 10-K (loader/ex21.py, schema ex21).

Used by the SEC company page (templates/_ex21_section.html): the company's own subsidiary list, and the filers whose Exhibit 21 lists
a company of the same name. Names are read from free text by rule, so the section says so and always links the filing.
"""
from __future__ import annotations

from app import db


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('ex21.subs') AS t").fetchone()["t"] is not None


def for_company(cik: str) -> dict | None:
    """{filing, subs, parents} for an SEC filer, or None when Exhibit 21 is not loaded or the filer has nothing."""
    cik = str(int(cik)) if str(cik).isdigit() else str(cik)
    try:
        with db.conn() as conn:
            if not _ok(conn):
                return None
            f = conn.execute("""SELECT cik, adsh, filed, exhibit, url, n FROM ex21.filings WHERE ltrim(cik, '0') = %s AND status = 'ok'
                                ORDER BY filed DESC LIMIT 1""", (cik,)).fetchone()
            subs = conn.execute("""SELECT name, jurisdiction FROM ex21.subs WHERE cik = %s AND adsh = %s ORDER BY line LIMIT 400""",
                                (f["cik"], f["adsh"])).fetchall() if f else []
            core = conn.execute("SELECT core FROM xref_names WHERE kind = 'sec' AND key = %s", (cik,)).fetchone()
            parents = []
            if core and core["core"] and len(core["core"]) >= 8:
                parents = conn.execute("""SELECT DISTINCT ON (s.cik) s.cik, s.name AS listed_as, x.name AS parent, f.url FROM ex21.subs s
                                          JOIN xref_names x ON x.kind = 'sec' AND x.key = ltrim(s.cik, '0')
                                          JOIN ex21.filings f ON f.cik = s.cik AND f.adsh = s.adsh
                                          WHERE s.core = %s AND ltrim(s.cik, '0') <> %s ORDER BY s.cik LIMIT 10""", (core["core"], cik)).fetchall()
    except Exception:  # noqa: BLE001 - an extra section; never fail the page
        return None
    if not subs and not parents:
        return None
    return {"filing": f, "subs": subs, "parents": parents}
