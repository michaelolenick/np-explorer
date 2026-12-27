#!/usr/bin/env python3
"""Tell the owner what is getting stale (owner, 2026-12-24: nothing is held back any more, "but tell me if something is getting
stale (email unless it looks urgent)"). Cron 06:50 on the live site, after the 04:30 source checks (app/freshness/boards.py).

Email (in the owner's daily digest): a dataset whose publisher has had something newer for WAIT days (most sources are refreshed weekly),
or a police source that has not loaded for 2 days; again every REMIND days while it lasts. A newer filing by a company on an
all-time leaderboard is not staleness: only figures from the last 18 months count. Text: only when the police releases or the source checks have stopped.

    python scripts/stale_watch.py           # queue what is due
    python scripts/stale_watch.py --now     # queue everything stale now, without waiting WAIT days
    python scripts/stale_watch.py --show    # print it, send nothing, remember nothing
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, mailer, sms  # noqa: E402

STATE = Path.home() / ".np_stale_watch.json"
WAIT, REMIND = 8, 7
NAMES = {"lobbying": "Lobbying filings", "nhtsa": "Vehicle recalls and complaints (NHTSA)", "fcc_uls": "Radio licenses (FCC)",
         "orangebook": "Drug patents (Orange Book)", "clinicaltrials": "Clinical trials", "fda_device": "Medical devices (FDA)",
         "fda_food": "Food recalls (FDA)"}
# reason in freshness_boards -> dataset. Reasons that mean "cannot be checked" are not staleness and are left out.
KINDS = [(r"^(?:company|loaded ipo)\b", "SEC company filings"), (r"^adviser .* filed a newer", "Investment advisers (Form ADV)"),
         (r"^Companies House has published", "UK companies"), (r"^Census", "Census imports")]
STALE = re.compile(r"newer|after our newest|changed since our copy|not loaded \(first|; loaded \d|exported .* loaded", re.I)


def dataset(reason: str) -> str | None:
    """The dataset a stored check result says is out of date, or None."""
    if not STALE.search(reason) or re.search(r"no check yet|could not check|no freshness check|not recorded", reason):
        return None
    m = re.search(r"this figure is from (\d{4}-\d\d-\d\d)", reason)
    if m and dt.date.fromisoformat(m.group(1)) < dt.date.today() - dt.timedelta(days=548):
        return None                                            # an old year's figure, still right for that year
    for pat, name in KINDS:
        if re.search(pat, reason):
            return name
    m = re.match(r"([a-z_]+): ", reason)
    return NAMES.get(m.group(1), m.group(1).replace("_", " ")) if m else None


# The newest record each dataset holds, and how many days old it may get before it means the loader has quietly stopped (owner, 2026-12-27: patents
# sat two months behind while the loader reported "no new release"). Set from how often the source publishes, with slack for holidays.
NEWEST = [("Patents", "SELECT max(granted) FROM pat_patents", 14), ("Trademarks", "SELECT max(src_date) FROM tm_marks", 6),
          ("Patent assignments", "SELECT max(src_date) FROM pat_assignments", 10), ("Insider trades", "SELECT max(filing_date) FROM sec_insider_filings", 10),
          ("Form D offerings", "SELECT max(filing_date) FROM sec_formd", 10), ("IPO registrations", "SELECT max(filed) FROM ipo_filings", 12),
          ("Lobbying filings", "SELECT max(dt_posted) FROM lda_filings", 10), ("Vehicle complaints", "SELECT max(received) FROM nhtsa.complaints", 10),
          ("Radio licenses", "SELECT max(grant_date) FROM fcc.licenses", 14), ("FERC filings", "SELECT max(filed) FROM ferc.documents", 7),
          ("Clinical trials", "SELECT max(last_update) FROM ct.studies", 10), ("Medical device clearances", "SELECT max(decision_date) FROM fdadevice.clearances", 35),
          ("Food recalls", "SELECT max(report_date) FROM food_recalls", 14), ("Investment advisers", "SELECT max(feed_date) FROM iapd_firms", 5),
          ("SAM registrations", "SELECT max(updated) FROM sam.entities", 45), ("Subawards", "SELECT max(action_date) FROM usasub.awards", 21),
          ("Foreign agents (FARA)", "SELECT max(registration_date) FROM fara_registrants", 35), ("Bank data (FDIC)", "SELECT max(updated) FROM fdic.institutions", 14),
          ("Utility dockets", "SELECT max(filed) FROM puc.dockets", 10), ("Economic data (FRED)", "SELECT max(last_updated) FROM fred.series", 14)]


def old_records(conn, today: dt.date | None = None) -> dict[str, str]:
    today, out = today or dt.date.today(), {}
    for name, sql, days in NEWEST:
        try:
            with conn.transaction():
                v = next(iter(conn.execute(sql.replace(" FROM", " AS d FROM", 1)).fetchone().values()))
        except Exception as e:  # noqa: BLE001 - one unreadable table must not hide the others
            out[f"{name}: newest record"] = f"could not be checked ({type(e).__name__})"
            continue
        v = v.date() if isinstance(v, dt.datetime) else v
        if v is None or (today - v).days > days:
            out[f"{name}: newest record"] = f"is from {v}, more than {days} days ago"
    return out


def stale(conn) -> dict[str, str]:
    """{what: detail}, the most rows first."""
    found: dict[str, dict] = {}
    for r in conn.execute("""SELECT reason, board, count(*) AS n FROM freshness_boards WHERE NOT ok AND checked > now() - interval '3 days'
                             GROUP BY 1, 2""").fetchall():
        name = dataset(r["reason"] or "")
        if name:
            f = found.setdefault(name, {"n": 0, "boards": set(), "eg": r["reason"]})
            f["n"] += r["n"]
            f["boards"].add(r["board"])
    out = {k: f"{f['n']:,} rows on {len(f['boards'])} leaderboard(s). Example: {f['eg'][:170]}"
           for k, f in sorted(found.items(), key=lambda kv: -kv[1]["n"])}
    for r in conn.execute("""SELECT s.region, s.country, max(u.started)::date AS last FROM police.sources s JOIN police.runs u ON u.source_key = s.key
                             WHERE s.active AND u.listed > 0 GROUP BY 1, 2 HAVING max(u.started) < now() - interval '2 days' ORDER BY 3""").fetchall():
        out[f"Police releases: {r['region']} ({r['country']})"] = f"the site has not loaded for us since {r['last']:%b} {r['last'].day}"
    out.update(old_records(conn))
    return out


def urgent(conn) -> list[str]:
    r = conn.execute("""SELECT (SELECT max(first_seen) FROM police.releases WHERE published_at >= current_date - 4) < now() - interval '30 hours' AS police,
                               (SELECT max(checked) FROM freshness_boards) < now() - interval '3 days' AS checks""").fetchone()
    return (["no new police releases in 30 hours"] if r["police"] else []) + (["the nightly source checks have stopped"] if r["checks"] else [])


def due(now: dict[str, str], state: dict, today: dt.date, at_once: bool = False) -> tuple[list[str], dict]:
    """(what to email, new state). state: {what: {"first": date, "told": date or None}}; what recovers is forgotten."""
    new, tell = {}, []
    for k in now:
        s = dict(state.get(k) or {"first": today.isoformat(), "told": None})
        age = (today - dt.date.fromisoformat(s["first"])).days
        wait = 0 if k.startswith("Police releases") or k.endswith("newest record") else WAIT       # already late when it gets here
        if (not s["told"] and (at_once or age >= wait)) or (s["told"] and (today - dt.date.fromisoformat(s["told"])).days >= REMIND):
            tell.append(k)
            s["told"] = today.isoformat()
        new[k] = s
    return tell, new


def main() -> None:
    db.pool.open(wait=True)
    show, today = "--show" in sys.argv, dt.date.today()
    with db.conn(timeout="60s") as conn:
        now, alarms = stale(conn), urgent(conn)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    tell, new = due(now, state.get("items", {}), today, "--now" in sys.argv or show)
    body = "\n".join(f"- {k} (seen since {new[k]['first']}): {now[k]}" for k in tell)
    subject = f"{len(tell)} getting stale: " + ", ".join(tell)
    if show:
        print("TEXT:", alarms, "\n" + subject + "\n" + body)
        return
    if tell and not mailer.notify_owner("Getting stale", subject, body + "\n\nNothing was held back or hidden."):
        raise SystemExit("not queued; tried again tomorrow")
    texted = state.get("texted")
    if alarms and texted != today.isoformat():
        if sms.owner("FURP: " + "; ".join(alarms) + ". Tell Claude."):
            texted = today.isoformat()
    STATE.write_text(json.dumps({"items": new, "texted": texted}))
    print(dt.datetime.now().isoformat(timespec="minutes"), subject if tell else "nothing new to report", "| text:", alarms)


if __name__ == "__main__":
    main()
