"""/admin/mcp: the connector's limits, who can change them, blocked accounts and usage (owner, 2026-12-23).

Super admins (app/space.py) and the addresses in the "MCP admins" setting. Only super admins change that list."""

from __future__ import annotations

from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import accounts, db, mcp_store as store

router = APIRouter()


def _who(request: Request) -> tuple[dict | None, bool]:
    """(user, is super admin) for someone allowed here, else (None, False)."""
    from app import space
    user = accounts.current_user(request)
    if not user:
        return None, False
    with db.conn() as conn:
        super_ = space.is_super(user, space.person_for(conn, user))
    return (user, super_) if super_ or user["email"].lower() in store.admin_emails() else (None, False)


@router.get("/admin/mcp", response_class=HTMLResponse, include_in_schema=False)
def admin_page(request: Request, msg: str = ""):
    user, super_ = _who(request)
    if not user:
        return RedirectResponse("/login?next=/admin/mcp", status_code=303)
    with db.conn() as conn:
        store.ensure(conn)
        totals = conn.execute("""SELECT count(*) AS calls, count(DISTINCT user_id) AS people,
                                        count(*) FILTER (WHERE status <> 'ok') AS not_ok
                                 FROM mcp_calls WHERE at > now() - interval '24 hours'""").fetchone()
        people = conn.execute("""SELECT u.id, u.email, u.created_at, count(c.id) AS calls,
                                        count(c.id) FILTER (WHERE c.at > now() - interval '24 hours') AS today,
                                        max(c.at) AS last, (b.user_id IS NOT NULL) AS blocked
                                 FROM users u JOIN mcp_tokens t ON t.user_id = u.id
                                 LEFT JOIN mcp_calls c ON c.user_id = u.id LEFT JOIN mcp_blocked b ON b.user_id = u.id
                                 GROUP BY u.id, b.user_id ORDER BY today DESC, last DESC NULLS LAST LIMIT 100""").fetchall()
        tools = conn.execute("""SELECT tool, status, count(*) AS n FROM mcp_calls WHERE at > now() - interval '7 days'
                                GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 30""").fetchall()
    limits = [{"key": k, "label": label, "value": store.limit(k), "default": d, "ceiling": c}
              for k, (d, c, label) in store.LIMITS.items()]
    from app.main import render
    resp = render(request, "admin_mcp.html", user=user, super_=super_, csrf=accounts.csrf(user), limits=limits,
                  texts={k: store.text_setting(k) for k in ("newsletter_url", "admin_emails")},
                  donate_on=store.text_setting("donate_checkout") == "on", totals=totals, people=people, tools=tools,
                  busy=store.overloaded(), msg=msg[:20])
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.post("/admin/mcp", include_in_schema=False)
async def admin_save(request: Request):
    user, super_ = _who(request)
    form = {k: v[0] for k, v in parse_qs((await request.body())[:8000].decode("utf-8", "replace"), keep_blank_values=True).items()}
    if not user or not accounts.csrf_ok(user, form):
        return RedirectResponse("/login?next=/admin/mcp", status_code=303)
    who, action = user["email"].lower(), form.get("action")
    if action == "limits":
        for key, (_, ceiling, _label) in store.LIMITS.items():
            value = form.get(key, "").strip()
            if value.isdigit() and min(int(value), ceiling) != store.limit(key):
                store.save(key, str(min(int(value), ceiling)), who)
    elif action == "settings":
        url = form.get("newsletter_url", "").strip()[:300]
        if not url or url.startswith("https://"):
            store.save("newsletter_url", url, who)
        store.save("donate_checkout", "on" if form.get("donate_checkout") == "1" else "off", who)
        if super_:
            store.save("admin_emails", form.get("admin_emails", "").strip()[:1000], who)
    elif action in ("block", "unblock") and form.get("user_id", "").isdigit():
        with db.conn() as conn:
            store.ensure(conn)
            if action == "block":
                conn.execute("INSERT INTO mcp_blocked (user_id, blocked_by) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                             (int(form["user_id"]), who))
                conn.execute("UPDATE mcp_tokens SET revoked_at = now() WHERE user_id = %s AND revoked_at IS NULL",
                             (int(form["user_id"]),))
            else:
                conn.execute("DELETE FROM mcp_blocked WHERE user_id = %s", (int(form["user_id"]),))
    return RedirectResponse("/admin/mcp?msg=saved", status_code=303)
