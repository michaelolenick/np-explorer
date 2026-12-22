"""Form ADV: IAPD is asked for each adviser's latest filing date. A row passes only when the filing it was built from
is that latest one.

cols, one of:
  {"crd": column, "funds": True}  a private-fund row: a newer filing's funds are loaded here (loader/adv_current.py),
                                  the caller reruns its query, so the newer figures are used; unreadable = held
  {"crd": column}                 an adviser-level row (AUM, staff): only the date is checked; newer = held
  {"pairs": column}               a row summed over advisers: a list of "crd|YYYY-MM-DD", each checked
"""

from __future__ import annotations

from app.freshness import as_date
from loader import adv_current

MAX_AGE_HOURS = 4
_seen: dict[str, tuple[float, object]] = {}     # crd -> (when, latest date): one request per adviser per run


def _date_only(crd: str):
    import time
    hit = _seen.get(crd)
    if not hit or time.time() - hit[0] > MAX_AGE_HOURS * 3600:
        hit = _seen[crd] = (time.time(), adv_current.latest_filed(crd))
    return hit[1]


def _latest(crd: str, funds: bool):
    """(latest date, problem)."""
    try:
        if funds:
            if adv_current.refresh(crd, max_age_hours=MAX_AGE_HOURS) not in ("ok", "bulk"):
                return None, f"IAPD: the current filing of adviser {crd} could not be checked or read"
            return adv_current.known(crd), None
        d = _date_only(crd)
        return (d, None) if d else (None, f"IAPD shows no current filing for adviser {crd}")
    except Exception as e:  # noqa: BLE001
        return None, f"IAPD: adviser {crd} could not be checked ({type(e).__name__})"


def check(rows: list[dict], cols: dict) -> list[str | None]:
    out = []
    for r in rows:
        if "pairs" in cols:
            pairs = [p.split("|") for p in r.get(cols["pairs"]) or []]
        else:
            pairs = [[r.get(cols["crd"]), str(r.get("filed"))]]
        reason = None if pairs and all(p[0] for p in pairs) else "no adviser number to check on IAPD"
        for crd, filed in [] if reason else pairs:
            d, reason = _latest(str(crd), bool(cols.get("funds")))
            if not reason and d != as_date(filed):
                reason = f"adviser {crd} filed a newer Form ADV on {d}; this figure is from {filed[:10]}"
            if reason:
                break
        out.append(reason)
    return out
