"""Leaderboard alert for production (2026-12-18). Run from cron every 10 minutes on the production box:

    */10 * * * * cd ~/np-explorer && set -a && . ./.env && set +a && PYTHONPATH=. .venv/bin/python -m scripts.board_watch

Why: on 2026-12-18 the nightly re-cluster's DROP ... CASCADE silently dropped seven leaderboard views and the pages sat
empty for hours behind the cache. Emails app.config.REPORT_TO (not the once-a-day digest) when a board that was built
with rows has a missing or empty view, when board_entries (the search index) is empty, or when a retired base table
has been kept over 40 hours. Boards never built (no board_meta row) or built with no rows are not reported. Each problem
is reported once a day. Prints the state; `--dry` prints and sends nothing.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

STATE = Path.home() / ".np_board_watch.json"


def problems(conn) -> dict[str, str]:
    """problem key -> one line of detail."""
    from loader import boards
    p = boards.board_problems(conn)
    out = {f"missing:{s}": f"{s}: view is missing" for s in p["missing"]}
    out.update({f"empty:{s}": f"{s}: view has zero rows" for s in p["empty"]})
    if p["entries_empty"]:
        out["entries"] = "board_entries (the board search index) is empty or missing"
    out.update({f"retired:{t}": f"retired table {t} kept over 40 hours (a view still reads it, or the drop failed)" for t in p["retired_kept"]})
    return out


def subject_for(keys: list[str], found: dict[str, str]) -> str:
    slugs = sorted({k.split(":", 1)[1] for k in keys if k.startswith(("missing:", "empty:"))})
    if slugs:
        return "FURP ALERT: leaderboard empty: " + ", ".join(slugs)
    if "entries" in keys:
        return "FURP ALERT: leaderboard search index empty"
    return "FURP ALERT: retired board table not dropped"


def email(subject: str, body: str) -> bool:
    from app import mailer
    from app.config import REPORT_FROM, REPORT_TO
    return mailer.send({"From": REPORT_FROM, "To": REPORT_TO, "Subject": subject, "TextBody": body, "MessageStream": "outbound"})


def main(argv: list[str] | None = None) -> int:
    dry = "--dry" in (argv if argv is not None else sys.argv[1:])
    from app import boards as B
    from loader import db
    with db.connect() as conn:
        found = problems(conn)
        n = len(B.BOARDS)
    today = dt.date.today().isoformat()
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    fresh = [k for k in found if st.get(k) != today]
    if fresh and not dry:
        body = "\n".join(found[k] for k in sorted(found)) + (
            "\n\nBoards rebuild from loader/boards.py (python scripts/load.py boards --only <slug>); the nightly re-cluster now keeps old "
            "boards serving until they are rebuilt (docs: memory board-cascade-drop-2026-12).")
        from app import emergency
        emergency.text("boards", f"{len(found)} leaderboard(s) empty or missing: {", ".join(sorted(found))[:80]}. They rebuild tonight; tell Claude to do it now.")
        if email(subject_for(fresh, found), body):
            st.update({k: today for k in fresh})
    if not dry:
        STATE.write_text(json.dumps({k: v for k, v in st.items() if k in found}))
    print(f"{n} boards checked;", "; ".join(found.values()) if found else "all populated", "ALERT" if found else "ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
