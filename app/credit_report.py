"""The daily report's credit-run numbers (owner, 2026-12-03): the Anthropic credit that expires Dec 13 2026 7:00 PM EST,
spent on bulk baseline explanations and person cross-indexing (loader/credit_run.py, loader/xlink_llm.py)."""

from __future__ import annotations

import datetime as dt
import os

CREDIT_TOTAL = float(os.environ.get("CREDIT_TOTAL", "105.80"))
KEEP = 5.00
EXPIRES = dt.datetime(2026, 12, 13, 19, 0)       # 7:00 PM EST


def numbers(conn) -> dict | None:
    try:
        led = conn.execute("""SELECT coalesce(sum(cost) FILTER (WHERE status = 'done'), 0) AS done,
                                     coalesce(sum(est) FILTER (WHERE status = 'sent'), 0) AS pend,
                                     coalesce(sum(written), 0) AS written, coalesce(sum(rejected), 0) AS rejected,
                                     coalesce(sum(cost) FILTER (WHERE status = 'done' AND ended > now() - interval '24 hours'), 0) AS day_cost,
                                     coalesce(sum(written) FILTER (WHERE ended > now() - interval '24 hours'), 0) AS day_written
                              FROM credit_ledger""").fetchone()
    except Exception:  # noqa: BLE001 - not set up
        return None
    try:
        x = conn.execute("""SELECT coalesce(sum(coalesce(cost, est)), 0) AS spent,
                                   coalesce(sum(coalesce(cost, est)) FILTER (WHERE created > now() - interval '24 hours'), 0) AS day_cost
                            FROM xlink_ledger""").fetchone()
        links = {r["status"]: r["n"] for r in conn.execute("SELECT status, count(*) AS n FROM person_links GROUP BY 1").fetchall()}
        groups = {r["status"]: r["n"] for r in conn.execute("SELECT status, count(*) AS n FROM xlink_groups GROUP BY 1").fetchall()}
    except Exception:  # noqa: BLE001
        x, links, groups = {"spent": 0, "day_cost": 0}, {}, {}
    pending_pages = conn.execute("SELECT count(*) AS n FROM credit_targets WHERE status = 'pending'").fetchone()["n"]
    spent = float(led["done"]) + float(x["spent"])
    remaining = CREDIT_TOTAL - spent - float(led["pend"])
    rate = float(led["day_cost"]) + float(x["day_cost"])
    room = max(0.0, remaining - KEEP)
    if room < 0.5:
        eta = "budget used"
    elif rate > 0.5:
        eta = (dt.datetime.now() + dt.timedelta(days=room / rate)).strftime("%b %d")
        if dt.datetime.now() + dt.timedelta(days=room / rate) > EXPIRES:
            eta = "after the Dec 13 expiry at this rate"
    else:
        eta = "unknown (no spend in the last 24 hours)"
    return {"credit_total": CREDIT_TOTAL, "spent": round(spent, 2), "running": round(float(led["pend"]), 2), "remaining": round(remaining, 2),
            "baseline_written": int(led["written"]), "baseline_rejected": int(led["rejected"]), "baseline_day": int(led["day_written"]),
            "pages_pending": pending_pages, "links_published": links.get("published", 0), "links_review": links.get("review", 0),
            "groups_proposed": sum(groups.values()), "groups_checked": groups.get("done", 0), "eta": eta,
            "expires": "Dec 13, 2026 7:00 PM EST"}
