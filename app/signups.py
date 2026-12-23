"""Every account sign-up, kept (owner, 2026-12-23: "Never lose a sign-up").

The users table holds each one from the moment it is submitted (a password sign-up not yet confirmed has status
"unverified"), with email, name, method, date, and the newsletter and Alliance choices. Each change is also written,
append-only, to the private blob container (prefix signups/), so the record survives the database. Nothing here
deletes anything. Super admins see and export the list at /admin/signups.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app import accounts, blobfiles, db, mcp_store as store

router = APIRouter()
log = logging.getLogger("np.signups")
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="signups")

LIST = """SELECT u.id, u.email, u.name, u.auth_method, u.status, u.created_at, u.last_login, u.newsletter, u.daily_blast,
       u.alliance, EXISTS (SELECT 1 FROM users_alliance_emails a WHERE a.email = u.email) AS applied
FROM users u ORDER BY u.created_at DESC"""


def backup(user_id: int) -> None:
    """A copy of the row as it is now. A failure is logged; the database row stays."""
    try:
        with db.conn() as conn:
            store.ensure(conn)
            row = conn.execute("""SELECT id, email, name, auth_method, status, created_at, newsletter, alliance, daily_blast
                                  FROM users WHERE id = %s""", (user_id,)).fetchone()
        if row:
            _writer.submit(_write, user_id, json.dumps(dict(row), default=str).encode())
    except Exception:  # noqa: BLE001 - never blocks a sign-up
        log.exception("sign-up copy not made for user %s", user_id)


def _write(user_id: int, body: bytes) -> None:
    try:
        blobfiles.put(f"signups/{user_id}/{time.time_ns()}.json", io.BytesIO(body), "application/json", len(body))
    except Exception:  # noqa: BLE001
        log.exception("sign-up copy not stored for user %s", user_id)


def _rows() -> list[dict]:
    with db.conn() as conn:
        store.ensure(conn)
        has = conn.execute("SELECT to_regclass('alliance_applications') AS t").fetchone()["t"] is not None
        source = "SELECT lower(email) AS email FROM alliance_applications" if has else "SELECT NULL::text AS email WHERE false"
        return conn.execute(f"WITH users_alliance_emails AS ({source}) " + LIST).fetchall()


def _super(request: Request) -> dict | None:
    from app import space
    user = accounts.current_user(request)
    if not user:
        return None
    with db.conn() as conn:
        return user if space.is_super(user, space.person_for(conn, user)) else None


def _cell(v) -> str:
    """A spreadsheet must not run what someone typed."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def as_csv(rows: list[dict]) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["email", "name", "method", "signed_up_utc", "email_confirmed", "newsletter", "alliance"])
    for r in rows:
        w.writerow([_cell(r["email"]), _cell(r["name"]), r["auth_method"], f"{r['created_at']:%Y-%m-%d %H:%M}",
                    "no" if r["status"] == "unverified" else "yes", "yes" if r["newsletter"] else "no",
                    "yes" if r["alliance"] or r["applied"] else "no"])
    return out.getvalue()


@router.get("/admin/signups", response_class=HTMLResponse, include_in_schema=False)
def page(request: Request):
    user = _super(request)
    if not user:
        return RedirectResponse("/login?next=/admin/signups", status_code=303)
    from app.main import render
    resp = render(request, "admin_signups.html", user=user, rows=_rows())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/admin/signups.csv", include_in_schema=False)
def export(request: Request):
    if not _super(request):
        return RedirectResponse("/login?next=/admin/signups", status_code=303)
    return Response(as_csv(_rows()), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="furp-signups.csv"', "Cache-Control": "no-store"})
