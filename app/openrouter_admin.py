"""/admin/openrouter: the owner approves (or revokes) OpenRouter for today (owner, 2026-12-12).

Only the owner's own Google sign-in opens it (anyone else gets a 404; a visitor who is not signed in is sent to Google
and back). The link is in every "approve OpenRouter?" email, with the reasons FURP wanted it. The approval is a row in
openrouter_approvals (both servers read it) and also writes ~/furp-config/openrouter_ok.txt on the server that took the
click, so the older file check still agrees.
"""

from __future__ import annotations

import logging
import os
from datetime import date
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import accounts, db, openrouter_gate

router = APIRouter()
log = logging.getLogger("np.openrouter_admin")
OWNERS = {e.strip().lower() for e in os.environ.get("OPENROUTER_ADMINS", openrouter_gate.OWNER).split(",") if e.strip()}
PATH = "/admin/openrouter"


def _owner(request: Request) -> dict | None:
    u = accounts.current_user(request)
    return u if u and (u.get("email") or "").lower() in OWNERS else None


def _page(request: Request, user: dict, notice: str = "") -> HTMLResponse:
    day = date.today()
    with db.conn() as conn:
        conn.execute(openrouter_gate.REQUESTS_SQL)
        conn.execute(openrouter_gate.APPROVALS_SQL)
        asks = conn.execute("SELECT at, what, why, detail FROM openrouter_requests ORDER BY at DESC LIMIT 10").fetchall()
        ok = conn.execute("SELECT approved_by, approved_at FROM openrouter_approvals WHERE day = %s AND NOT revoked", (day,)).fetchone()
    return accounts._render(request, "admin_openrouter.html", asks=asks, approved=ok, day=day.isoformat(), notice=notice,
                            used=openrouter_gate._used_today(), cap=openrouter_gate.DAILY_CAP,
                            file_ok=openrouter_gate._file_allowed(), csrf_token=accounts.csrf(user),
                            why_general=openrouter_gate.WHY_GENERAL)


@router.get(PATH, response_class=HTMLResponse)
def openrouter_page(request: Request):
    user = accounts.current_user(request)
    if not user:
        if accounts.google_enabled():
            return RedirectResponse("/auth/google?next=" + quote(PATH), status_code=303)
        return RedirectResponse("/login?next=" + quote(PATH), status_code=303)
    if not _owner(request):
        return HTMLResponse("Not found", status_code=404)
    return _page(request, user)


@router.post(PATH, response_class=HTMLResponse)
async def openrouter_act(request: Request):
    user = _owner(request)
    form = await accounts._form(request)
    if not user or not accounts.csrf_ok(user, form):
        return HTMLResponse("Not found", status_code=404)
    day = date.today()
    revoke = form.get("action") == "revoke"
    with db.conn() as conn:
        conn.execute(openrouter_gate.APPROVALS_SQL)
        conn.execute("""INSERT INTO openrouter_approvals (day, approved_by, revoked) VALUES (%s, %s, %s)
                        ON CONFLICT (day) DO UPDATE SET revoked = excluded.revoked, approved_by = excluded.approved_by,
                                                        approved_at = now()""", (day, user["email"], revoke))
    openrouter_gate._db_cache.clear()
    f = openrouter_gate._dir() / "openrouter_ok.txt"
    try:
        if revoke:
            f.unlink(missing_ok=True)
        else:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f"until {day.isoformat()}\n")
    except OSError:
        log.warning("could not update openrouter_ok.txt on this server")
    log.warning("openrouter %s for %s by %s", "revoked" if revoke else "approved", day, user["email"])
    return _page(request, user, "Approval removed for today." if revoke else f"Approved for today ({day.isoformat()}).")
