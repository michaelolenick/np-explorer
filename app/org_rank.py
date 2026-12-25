"""Which organization a name or an EIN most likely means, best first (owner, 2026-12-25): `search` for assistants
gave small local chapters for "American Red Cross" and nothing at all for an EIN.

An EIN (with or without the dash) gives that organization. A name is scored on how well it matches, whether it is the
national body's name, the names the organization is also known by (org_alt_names), and size, together: an exact name
with no money on file no longer beats a national organization that has billions.
"""

from __future__ import annotations

import math
import re

from app import db
from app.names import normalize_org, query_tokens

_EIN = re.compile(r"\s*(?:EIN\s*[:#]?\s*)?(\d{2})\s*[-\u2010-\u2015]?\s*(\d{7})\s*", re.I)
_FILLER = frozenset("the of inc incorporated corp corporation co company llc ltd and for in a an".split())
_NATIONAL = frozenset("national international worldwide america american usa us".split())
_BODY = frozenset("industrie council headquarter office association federation organization".split())   # as _words gives them
CANDIDATES = 500          # the largest name matches that are scored
COMMON = 20               # a name this many organizations share is a federation's or a chain's
UNKNOWN_SIZE = 3.5        # a national body with no figures on file (a church need not file) counts as about $10 million

_COLS = """o.ein, o.name, o.name_norm, o.dba, o.city, o.state, coalesce(nn.ntee_code, upper(left(o.ntee, 3))) AS ntee,
           o.latest_filing_year, o.latest_total_revenue, o.latest_total_assets"""


def ein(q: str) -> str | None:
    """The nine digits when the text is an EIN: 530196605, 53-0196605, "EIN 53-0196605"."""
    m = _EIN.fullmatch(q or "")
    return m[1] + m[2] if m else None


def _words(name: str | None) -> list[str]:
    words = re.sub(r"\bu s a\b", "usa", normalize_org(name)).split()
    words = [w for w in words if w not in _FILLER] or words
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words]   # club = clubs


def is_national(name: str | None, words: list[str]) -> bool:
    """The name is the words asked for plus only words such as National, International, Worldwide or of America."""
    have = _words(name)
    extra = set(have) - set(words)
    return bool(extra & (_NATIONAL | {"federation"})) and set(words) <= set(have) and extra <= _NATIONAL | _BODY


def size(o: dict) -> float:
    return math.log10(1 + max(o.get("latest_total_revenue") or 0, o.get("latest_total_assets") or 0, 0)) / 2


def rank(rows: list[dict], q: str) -> list[dict]:
    words = _words(q)
    national = {o["ein"] for o in rows if is_national(o["name"], words) or is_national(o.get("dba"), words)}
    # No national body with figures: the first one stands in, for names many organizations share (the Salvation Army).
    stand_in = min(national) if national and len(rows) >= COMMON \
        and not any(size(o) for o in rows if o["ein"] in national) else None

    shared = sum(1 for o in rows if o.get("known_as"))      # many chapters are "known as" the common name: says little

    def score(o: dict) -> float:
        have = _words(o["name"])
        s = UNKNOWN_SIZE if o["ein"] == stand_in else size(o)
        s += 2.0 if o["ein"] in national else 1.0 if have == words else 0.0
        s += (1.0 if shared == 1 else 0.3) if o.get("known_as") else 0.0
        if set(words) <= set(have):
            s += len(set(words)) / len(set(have))
        elif not o.get("known_as") and not set(words) <= set(_words(o.get("dba"))):
            s -= 1.5                                     # only the start of a word matched ("way" in "Wayne")
        return s

    return sorted(rows, key=lambda o: (-score(o), o["ein"]))


def search(q: str, limit: int = 10) -> list[dict]:
    from app import aliases, queries
    number = ein(q)
    if number:
        with db.conn() as conn:
            return conn.execute(f"""SELECT {_COLS} FROM organizations o LEFT JOIN nonprofit_ntee nn ON nn.ein = o.ein
                                    WHERE o.ein = %s""", (number,)).fetchall()
    tokens = query_tokens(" ".join(_words(q)))
    if not tokens:
        return []
    known = aliases.squash(aliases.alias_norm(q))
    with db.conn() as conn:
        rows = conn.execute(f"""
            WITH named AS (SELECT ein FROM organizations WHERE name_tsv @@ to_tsquery('simple', %(ts)s)
                           ORDER BY latest_total_revenue DESC NULLS LAST, ein LIMIT {CANDIDATES}),
                 same AS (SELECT ein FROM organizations WHERE name_norm = %(norm)s
                          ORDER BY latest_total_revenue DESC NULLS LAST, ein LIMIT 100),
                 known AS (SELECT DISTINCT ein FROM org_alt_names
                           WHERE replace(alias_norm, ' ', '') = %(known)s AND source <> 'acronym' LIMIT {CANDIDATES})
            SELECT {_COLS}, o.ein IN (SELECT ein FROM known) AS known_as
            FROM (SELECT ein FROM named UNION SELECT ein FROM same UNION SELECT ein FROM known) c
            JOIN organizations o ON o.ein = c.ein LEFT JOIN nonprofit_ntee nn ON nn.ein = o.ein""",
                            {"ts": queries._tsq(tokens, True), "norm": normalize_org(q),
                             "known": known if len(known) > 2 else ""}).fetchall()
    found = rank(rows, q)[:limit]
    if len(found) < min(3, limit):                       # few matches: the misspelling search fills in after them
        have = {o["ein"] for o in found}
        found += [o for o in queries.search_orgs(q, limit) if o["ein"] not in have]
    return found[:limit]
