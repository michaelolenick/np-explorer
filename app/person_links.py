"""Published model-checked person links (loader/xlink_llm.py, owner 2026-12-03): records that two independent model
readings both rated at 0.9 or more as one person, shown on /who/person/<id> beside the heuristic grouping.
Only status 'published' rows are ever shown; 'review' rows (lower confidence) stay in the table for review."""

from __future__ import annotations

from app import db


def for_records(ids: list[int], limit: int = 12) -> list[dict]:
    """Other records the model checks tie to any of these records: {id, src_label, name, role, org, place, years, confidence, reason}."""
    from app import who
    if not ids:
        return []
    try:
        with db.conn() as c:
            links = c.execute("""SELECT CASE WHEN id_a = ANY(%(ids)s) THEN id_b ELSE id_a END AS other, confidence, reason
                                 FROM person_links WHERE status = 'published' AND (id_a = ANY(%(ids)s) OR id_b = ANY(%(ids)s))
                                 ORDER BY confidence DESC LIMIT 60""", {"ids": ids}).fetchall()
            other = [r["other"] for r in links if r["other"] not in ids]
            if not other:
                return []
            recs = {r["id"]: r for r in c.execute("""SELECT id, src, name, role, org, city, state, y1, y2 FROM person_index WHERE id = ANY(%s)""",
                                                  (other,)).fetchall()}
    except Exception:  # noqa: BLE001 - a missing table or a slow query never breaks the page
        return []
    out, seen = [], set()
    for l in links:
        r = recs.get(l["other"])
        if not r or r["id"] in seen:
            continue
        seen.add(r["id"])
        out.append({"id": r["id"], "src_label": who.SRC.get(r["src"], ("other", r["src"]))[1], "name": r["name"], "role": r["role"],
                    "org": r["org"], "place": ", ".join(x for x in (r["city"], r["state"]) if x), "years": who.yrs(r),
                    "confidence": float(l["confidence"]), "reason": l["reason"]})
        if len(out) >= limit:
            break
    return out
