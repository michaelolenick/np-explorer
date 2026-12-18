"""Daily rollup of the verified-human metric, Cloudflare cross-check, and the owner's daily email (production cron, np-hv).

    python scripts/hv_rollup.py daily            roll up finished days, refresh Cloudflare (last 7 days), email the owner (prod only)
    python scripts/hv_rollup.py backfill         Cloudflare history: daily totals ~364 days, likely-human 30 days (any box; Cloudflare reads only)
    python scripts/hv_rollup.py email [--force]  send the daily email now (--force: from any APP_ENV, for one test send)

Needs the environment of the app (.env: DATABASE_URL, CLOUDFLARE_*, POSTMARK_SERVER_TOKEN). Prints counts only, never credentials.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

from app import humans, mailer  # noqa: E402
from app.config import APP_ENV, DATABASE_URL, REPORT_TO  # noqa: E402


def connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True, application_name="hv_rollup")


def send_email(conn) -> bool:
    m = humans.email_text(conn)
    if not m:
        print("no verified-human day to report yet")
        return False
    summary, body = m
    ok = mailer.send({"From": mailer.address("reports", "FURP"), "To": REPORT_TO, "Subject": mailer.report_subject(summary),
                      "TextBody": body, "MessageStream": "outbound"}, timeout=45)
    print("email accepted by Postmark" if ok else "email NOT accepted by Postmark")
    return ok


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "daily"
    with connect() as conn:
        if cmd == "daily":
            if APP_ENV != "prod":
                print("daily runs on production only (dev collects nothing and sends no email)")
                return 0
            print("rolled up:", [str(d) for d in humans.rollup(conn)])
            print("cloudflare:", humans.cloudflare_pull(conn, days_total=7, adaptive_days=7))
            return 0 if send_email(conn) else 1
        if cmd == "backfill":
            print("cloudflare:", humans.cloudflare_pull(conn, days_total=364, adaptive_days=30))
            return 0
        if cmd == "email":
            if APP_ENV != "prod" and "--force" not in argv:
                print("email goes out from production only (use --force for a test send)")
                return 0
            return 0 if send_email(conn) else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
