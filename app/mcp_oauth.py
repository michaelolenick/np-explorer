"""OAuth 2.1 for the MCP server, and the sign-in pages behind it (owner, 2026-12-23).

mcp.furp.org serves the metadata, client registration, token and revoke endpoints (called by the assistant's servers);
the sign-in pages are on furp.org (opened in the person's browser), so Google sign-in uses the redirect address already
registered. Authorization code with PKCE (S256) only; public clients; access tokens last an hour, refresh tokens rotate.

Signing in here never creates a website session: the accounts are shared, the website's own login rules are unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from app import accounts, contact, db, mcp_store as store, signups
from app.config import SITE_URL

router = APIRouter()
log = logging.getLogger("np.mcp")

BASE = os.environ.get("MCP_BASE_URL", "https://mcp.furp.org").rstrip("/")
RESOURCE = BASE + "/mcp"
BROWSER_COOKIE = "furp_mcp_flow"
ACCESS_SECONDS = 3600
REFRESH_DAYS = 30
CODE_SECONDS = 120
REQUEST_MINUTES = 45
NOTICE = "FURP requires a free account to use this connector."
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Authorization, Mcp-Protocol-Version",
        "Cache-Control": "no-store"}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _err(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description}, status_code=status, headers=CORS)


# --- discovery ----------------------------------------------------------------------------------

def _resource_doc(resource: str) -> dict:
    return {"resource": resource, "authorization_servers": [BASE], "bearer_methods_supported": ["header"],
            "scopes_supported": ["furp:read"], "resource_name": "FURP public records (free account required)",
            "resource_documentation": f"{SITE_URL}/developers/claude"}


OPENAI_CHALLENGE = Path.home() / "furp-config" / "openai-apps-challenge.txt"


@router.get("/.well-known/openai-apps-challenge", include_in_schema=False)
def openai_challenge():
    """OpenAI's proof that we own this host: the token its plugin portal shows, as plain text (owner, 2026-12-23)."""
    try:
        return PlainTextResponse(OPENAI_CHALLENGE.read_text().strip(), headers={"Cache-Control": "no-store"})
    except OSError:
        return PlainTextResponse("no token set", status_code=404, headers={"Cache-Control": "no-store"})


@router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
def protected_root():
    return JSONResponse(_resource_doc(BASE), headers=CORS)


@router.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
def protected_mcp():
    return JSONResponse(_resource_doc(RESOURCE), headers=CORS)


@router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
@router.get("/.well-known/oauth-authorization-server/mcp", include_in_schema=False)
def server_metadata():
    return JSONResponse({
        "issuer": BASE, "authorization_endpoint": f"{SITE_URL}/oauth/authorize", "token_endpoint": f"{BASE}/token",
        "registration_endpoint": f"{BASE}/register", "revocation_endpoint": f"{BASE}/revoke",
        "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["furp:read"], "service_documentation": f"{SITE_URL}/developers/claude"}, headers=CORS)


@router.options("/register", include_in_schema=False)
@router.options("/token", include_in_schema=False)
@router.options("/revoke", include_in_schema=False)
def preflight():
    return Response(status_code=204, headers=CORS)


# --- client registration ------------------------------------------------------------------------

def redirect_ok(uri: str) -> bool:
    """https anywhere, or http only back to the person's own machine."""
    try:
        u = urlsplit(uri)
    except ValueError:
        return False
    if u.fragment or u.username or not u.hostname or len(uri) > 500 or any(c in uri for c in "\"'<> \r\n\\"):
        return False
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"))


@router.post("/register", include_in_schema=False)
async def register(request: Request):
    if store.over(f"reg:{_ip(request)}", 3600, 30) or store.over("reg:all", 86400, 2000):
        return _err("temporarily_unavailable", "Too many registrations; try later.", 429)
    try:
        body = await request.json()
        uris = body.get("redirect_uris")
        name = str(body.get("client_name") or "An MCP client")[:80]
    except Exception:  # noqa: BLE001
        return _err("invalid_client_metadata", "Send JSON.")
    if not isinstance(uris, list) or not 1 <= len(uris) <= 8 or not all(isinstance(x, str) and redirect_ok(x) for x in uris):
        return _err("invalid_redirect_uri", "redirect_uris must be https, or http on localhost.")
    client_id = "furp_" + secrets.token_urlsafe(18)
    from psycopg.types.json import Jsonb
    with db.conn() as conn:
        store.ensure(conn)
        conn.execute("INSERT INTO mcp_clients (client_id, name, redirect_uris, ip) VALUES (%s, %s, %s, %s)",
                     (client_id, name, Jsonb(uris), _ip(request)))
    return JSONResponse({"client_id": client_id, "client_name": name, "redirect_uris": uris,
                         "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
                         "response_types": ["code"]}, status_code=201, headers=CORS)


def _same_redirect(given: str, registered: list[str]) -> bool:
    """Exact match; for a loopback address any port is allowed (RFC 8252)."""
    if given in registered:
        return True
    g = urlsplit(given)
    return g.scheme == "http" and g.hostname in ("localhost", "127.0.0.1", "::1") and any(
        (r := urlsplit(x)).scheme == "http" and r.hostname == g.hostname and r.path == g.path for x in registered)


# --- the sign-in pages (furp.org) ----------------------------------------------------------------

WEB_CLIENT = "furp-web"                      # a plain sign-up from the website (/for-ai)


@router.get("/oauth/join", include_in_schema=False)
def join_account(request: Request):
    from psycopg.types.json import Jsonb
    if store.over(f"authz:{_ip(request)}", 3600, 60):
        return _page(request, "problem", 429, message="Too many sign-in attempts. Try again in an hour.")
    rid, browser = secrets.token_urlsafe(24), request.cookies.get(BROWSER_COOKIE) or secrets.token_urlsafe(24)
    back = f"{SITE_URL}/developers/claude"
    with db.conn() as conn:
        store.ensure(conn)
        conn.execute("INSERT INTO mcp_clients (client_id, name, redirect_uris) VALUES (%s, 'FURP', %s) ON CONFLICT DO NOTHING",
                     (WEB_CLIENT, Jsonb([back])))
        conn.execute("""INSERT INTO mcp_auth_requests (id, client_id, redirect_uri, state, challenge, resource, browser_hash,
                            expires_at) VALUES (%s,%s,%s,'','-','',%s, now() + make_interval(mins => %s))""",
                     (rid, WEB_CLIENT, back, _hash(browser), REQUEST_MINUTES))
    resp = RedirectResponse(f"/oauth/authorize?r={rid}", status_code=303)
    resp.set_cookie(BROWSER_COOKIE, browser, max_age=REQUEST_MINUTES * 60, httponly=True, secure=accounts._secure(),
                    samesite="lax", path="/")
    return resp


def _page(request: Request, step: str, status: int = 200, **ctx) -> HTMLResponse:
    from app.main import render
    resp = render(request, "mcp_authorize.html", status_code=status, step=step, notice=NOTICE,
                  google=accounts.google_enabled(), token=contact.issue_token(), password_min=accounts.PASSWORD_MIN, **ctx)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _flow(conn, request: Request, rid: str) -> dict | None:
    """The pending request, only in the browser that started it."""
    store.ensure(conn)
    row = conn.execute("""SELECT r.*, c.name AS client_name FROM mcp_auth_requests r JOIN mcp_clients c USING (client_id)
                          WHERE r.id = %s AND r.expires_at > now()""", (rid[:64],)).fetchone() if rid else None
    cookie = request.cookies.get(BROWSER_COOKIE) or ""
    return row if row and hmac.compare_digest(row["browser_hash"], _hash(cookie)) else None


EXPIRED = "That sign-in has expired. Go back to your assistant and connect FURP again."


def raw_state(request: Request) -> str | None:
    """The assistant's `state` exactly as it stands in the address: never decoded, re-encoded or shortened, because the assistant may have
    signed or encrypted it (2026-12-25: Google's is over 1,050 characters, a 600-character cut broke every Gemini connection). None: not sent.
    Only characters that may not stand in an address at all (a space, a quote, <, >, a control or non-ASCII byte) are percent-encoded."""
    found = None
    for part in request.scope.get("query_string", b"").split(b"&"):
        name, eq, value = part.partition(b"=")
        if name == b"state" and eq:
            found = "".join(chr(b) if 0x21 <= b <= 0x7e and chr(b) not in '"<>' else f"%{b:02X}" for b in value)
    return found


@router.get("/oauth/authorize", response_class=HTMLResponse, include_in_schema=False)
def authorize(request: Request, client_id: str = "", redirect_uri: str = "", response_type: str = "",
              code_challenge: str = "", code_challenge_method: str = "", resource: str = "", r: str = "", error: str = ""):
    if r:                                               # coming back to a request already started
        with db.conn() as conn:
            flow = _flow(conn, request, r)
        return _step(request, flow, error) if flow else _page(request, "problem", 400, message=EXPIRED)
    with db.conn() as conn:
        store.ensure(conn)
        client = conn.execute("SELECT * FROM mcp_clients WHERE client_id = %s", (client_id[:64],)).fetchone()
    if not client or client_id == WEB_CLIENT or not _same_redirect(redirect_uri, client["redirect_uris"]) or not redirect_ok(redirect_uri):
        return _page(request, "problem", 400, message="This connection request isn't valid. Remove FURP in your assistant and add it again.")
    if response_type != "code" or code_challenge_method != "S256" or not 40 <= len(code_challenge) <= 128:
        return _page(request, "problem", 400, message="Your assistant asked for a sign-in method FURP doesn't support.")
    if store.over(f"authz:{_ip(request)}", 3600, 60):
        return _page(request, "problem", 429, message="Too many sign-in attempts. Try again in an hour.")
    rid, browser = secrets.token_urlsafe(24), request.cookies.get(BROWSER_COOKIE) or secrets.token_urlsafe(24)
    with db.conn() as conn:
        conn.execute("""INSERT INTO mcp_auth_requests (id, client_id, redirect_uri, state, challenge, resource, browser_hash,
                            expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s, now() + make_interval(mins => %s))""",
                     (rid, client_id, redirect_uri, raw_state(request), code_challenge, resource, _hash(browser), REQUEST_MINUTES))
    resp = RedirectResponse(f"/oauth/authorize?r={rid}", status_code=303)
    resp.set_cookie(BROWSER_COOKIE, browser, max_age=REQUEST_MINUTES * 60, httponly=True, secure=accounts._secure(),
                    samesite="lax", path="/")
    return resp


def _step(request: Request, flow: dict, error: str = "") -> HTMLResponse:
    host = urlsplit(flow["redirect_uri"]).hostname
    if not flow["user_id"]:
        return _page(request, "signin", r=flow["id"], client=flow["client_name"], host=host, error=error[:20])
    with db.conn() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = %s", (flow["user_id"],)).fetchone()
        # The person already allowed this same client and it is still connected: not asked again. A client that registered anew
        # always gets the Allow page (owner, 2026-12-23).
        allowed = conn.execute("""SELECT 1 FROM mcp_tokens WHERE client_id = %s AND user_id = %s AND kind = 'refresh'
                                  AND revoked_at IS NULL AND expires_at > now() LIMIT 1""", (flow["client_id"], flow["user_id"])).fetchone()
    if allowed and user["status"] == "active" and flow["client_id"] != WEB_CLIENT:
        return _leave(request, flow, user["id"])
    return _page(request, "consent", r=flow["id"], client=flow["client_name"], host=host, email=user["email"],
                 first=user["status"] == "new", person_name=user["name"] or "", subscribed=user["newsletter"], error=error[:20])


def _leave(request: Request, flow: dict, user_id: int, **ctx) -> HTMLResponse:
    """Issue the code and send the browser back to the assistant."""
    code = secrets.token_urlsafe(32)
    with db.conn() as conn:
        if not conn.execute("DELETE FROM mcp_auth_requests WHERE id = %s RETURNING 1", (flow["id"],)).fetchone():
            return _page(request, "problem", 400, message=EXPIRED)
        conn.execute("""INSERT INTO mcp_codes (code_hash, client_id, user_id, redirect_uri, challenge, expires_at)
                        VALUES (%s,%s,%s,%s,%s, now() + make_interval(secs => %s))""",
                     (_hash(code), flow["client_id"], user_id, flow["redirect_uri"], flow["challenge"], CODE_SECONDS))
    target = _with(flow["redirect_uri"], {"code": code, "iss": BASE}, flow["state"])
    # A page that moves on by itself, not a redirect: the site's form-action policy would block a redirected form post.
    # When there is something to click first (the newsletter link), it waits for the person.
    return _page(request, "leaving", target=target, client=flow["client_name"], **ctx)


def _back(rid: str, error: str = "") -> RedirectResponse:
    return RedirectResponse("/oauth/authorize?" + urlencode({"r": rid, **({"error": error} if error else {})}), status_code=303)


def _signed_in(conn, flow_id: str, user_id: int) -> None:
    conn.execute("UPDATE mcp_auth_requests SET user_id = %s WHERE id = %s", (user_id, flow_id))


async def _form(request: Request) -> dict:
    body = (await request.body())[:8000].decode("utf-8", "replace")
    return {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}


@router.post("/oauth/password", include_in_schema=False)
async def password_login(request: Request):
    form = await _form(request)
    rid = form.get("r", "")
    with db.conn() as conn:
        flow = _flow(conn, request, rid)
    if not flow:
        return _page(request, "problem", 400, message=EXPIRED)
    email = accounts.normalize_email(form.get("email"))
    if not email:
        return _back(rid, "email")
    if store.over(f"pw:{email}", 900, 8) or store.over(f"pwip:{_ip(request)}", 3600, 40):
        return _back(rid, "limit")
    with db.conn() as conn:
        user = accounts.check_password(conn, email, form.get("password", ""))
        if not user:
            return _back(rid, "wrong")
        conn.execute("UPDATE users SET last_login = now() WHERE id = %s", (user["id"],))
        _signed_in(conn, rid, user["id"])
    return _back(rid)


async def _email_link(request: Request, purpose: str):
    """Create an account or reset a password: both answer the same way whether or not the address is known."""
    form = await _form(request)
    rid = form.get("r", "")
    with db.conn() as conn:
        flow = _flow(conn, request, rid)
    if not flow:
        return _page(request, "problem", 400, message=EXPIRED)
    if contact.is_bot(form):
        return _page(request, "sent", r=rid)
    email, password = accounts.normalize_email(form.get("email")), form.get("password", "")
    if not email:
        return _back(rid, "email")
    if purpose == "signup" and not accounts.PASSWORD_MIN <= len(password) <= accounts.PASSWORD_MAX:
        return _back(rid, "short")
    if store.over(f"mail:{email}", 3600, 3) or store.over(f"mailip:{_ip(request)}", 3600, 10) \
            or store.over("signups", 86400, store.limit("signups_per_day")):
        return _back(rid, "limit")
    with db.conn() as conn:
        exists = conn.execute("""SELECT 1 FROM users u JOIN user_passwords p ON p.user_id = u.id WHERE u.email = %s""",
                              (email,)).fetchone()
        kind = "reset" if purpose == "reset" or exists else "signup"     # never replace a password without its owner's click
        new_id = None
        if kind == "signup" and purpose == "signup":                      # kept even if the link is never used
            row = conn.execute("""INSERT INTO users (email, auth_method, status) VALUES (%s, 'password', 'unverified')
                                  ON CONFLICT (email) DO NOTHING RETURNING id""", (email,)).fetchone()
            new_id = row["id"] if row else None
        sent = accounts.send_account_link(conn, email, kind, f"{SITE_URL}/oauth/verify",
                                          password if kind == "signup" else None, rid, _ip(request))
    if new_id:
        signups.backup(new_id)
    return _page(request, "sent", r=rid) if sent else _back(rid, "send")


@router.post("/oauth/signup", include_in_schema=False)
async def signup(request: Request):
    return await _email_link(request, "signup")


@router.post("/oauth/reset", include_in_schema=False)
async def reset(request: Request):
    return await _email_link(request, "reset")


def _email_token(conn, t: str) -> dict | None:
    store.ensure(conn)
    return conn.execute("""SELECT * FROM account_email_tokens WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()""",
                        (_hash(t),)).fetchone() if t and len(t) < 100 else None


@router.get("/oauth/verify", response_class=HTMLResponse, include_in_schema=False)
def verify_page(request: Request, t: str = "", error: str = ""):
    """A button, not an automatic action: mail scanners open links."""
    with db.conn() as conn:
        row = _email_token(conn, t)
    if not row:
        return _page(request, "problem", 400, message="That link has expired or was already used. Connect FURP again to get a new one.")
    return _page(request, "verify", t=t, email=row["email"], purpose=row["purpose"], error=error[:20])


@router.post("/oauth/verify", include_in_schema=False)
async def verify(request: Request):
    form = await _form(request)
    t = form.get("t", "")
    with db.conn() as conn:
        row = _email_token(conn, t)
        if not row:
            return _page(request, "problem", 400, message="That link has expired or was already used.")
        pw_hash = row["pw_hash"]
        if row["purpose"] == "reset":
            password = form.get("password", "")
            if not accounts.PASSWORD_MIN <= len(password) <= accounts.PASSWORD_MAX:
                return RedirectResponse("/oauth/verify?" + urlencode({"t": t, "error": "short"}), status_code=303)
            pw_hash = accounts.hash_password(password)
        if not conn.execute("UPDATE account_email_tokens SET used_at = now() WHERE token_hash = %s AND used_at IS NULL RETURNING 1",
                            (_hash(t),)).fetchone():
            return _page(request, "problem", 400, message="That link was already used.")
        user = accounts.account_for(conn, row["email"], "password")
        conn.execute("""INSERT INTO user_passwords (user_id, pw_hash) VALUES (%s, %s)
                        ON CONFLICT (user_id) DO UPDATE SET pw_hash = excluded.pw_hash, updated = now()""", (user["id"], pw_hash))
        if row["purpose"] == "reset":                                    # a new password signs out every connection
            conn.execute("UPDATE mcp_tokens SET revoked_at = now() WHERE user_id = %s AND revoked_at IS NULL", (user["id"],))
        flow = _flow(conn, request, row["request_id"] or "")
        if flow:
            _signed_in(conn, flow["id"], user["id"])
    signups.backup(user["id"])
    if flow:
        return _back(flow["id"])
    return _page(request, "done")


@router.get("/oauth/google", include_in_schema=False)
def google_start(request: Request, r: str = ""):
    with db.conn() as conn:
        flow = _flow(conn, request, r)
    if not flow or not accounts.google_enabled():
        return _page(request, "problem", 400, message=EXPIRED)
    state = "mcp." + secrets.token_urlsafe(24)
    url = accounts.GOOGLE_AUTH + "?" + urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"], "redirect_uri": f"{SITE_URL}/auth/google/callback",
        "response_type": "code", "scope": "openid email profile", "state": state, "prompt": "select_account"})
    resp = RedirectResponse(url, status_code=303)
    resp.set_cookie(accounts.STATE_COOKIE, f"{state}|{flow['id']}", max_age=600, httponly=True, secure=accounts._secure(),
                    samesite="lax", path="/auth/google")
    return resp


def google_finish(request: Request, rid: str, email: str, name: str | None):
    """Called by accounts.google_callback for a sign-in that started here (Google has verified the address)."""
    with db.conn() as conn:
        flow = _flow(conn, request, rid)
        if not flow:
            return _page(request, "problem", 400, message=EXPIRED)
        user = accounts.account_for(conn, email, "google", name)
        _signed_in(conn, rid, user["id"])
    signups.backup(user["id"])
    resp = _back(rid)
    resp.delete_cookie(accounts.STATE_COOKIE, path="/auth/google")
    return resp


@router.post("/oauth/consent", response_class=HTMLResponse, include_in_schema=False)
async def consent(request: Request):
    form = await _form(request)
    rid = form.get("r", "")
    with db.conn() as conn:
        flow = _flow(conn, request, rid)
    if not flow or not flow["user_id"]:
        return _page(request, "problem", 400, message=EXPIRED)
    if form.get("decision") != "allow":
        target = _with(flow["redirect_uri"], {"error": "access_denied", "iss": BASE}, flow["state"])
        with db.conn() as conn:
            conn.execute("DELETE FROM mcp_auth_requests WHERE id = %s", (rid,))
        return _page(request, "leaving", target=target, client=flow["client_name"])
    with db.conn() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = %s", (flow["user_id"],)).fetchone()
    alliance_wanted = False
    if user["status"] == "new":                          # first time: the name and the two questions
        name = " ".join(form.get("name", "").split())[:200]
        if not name:
            return _back(rid, "name")
        news = form.get("newsletter") == "1"
        alliance_wanted = form.get("alliance") == "1"
        with db.conn() as conn:
            conn.execute("""UPDATE users SET name = %s, status = 'active', newsletter = %s, newsletter_at = now(),
                                alliance = %s, alliance_at = now() WHERE id = %s""", (name, news, alliance_wanted, user["id"]))
        signups.backup(user["id"])
        if alliance_wanted:
            from app import alliance
            alliance.submit({"name": name, "email": user["email"], "location": "(not asked)", "organization": None,
                             "how": "Ticked \"become a member of the FURP Alliance\" while connecting the MCP connector.",
                             "why": "(not asked)"})
        subscribe = news
    else:
        subscribe = False
    if flow["client_id"] == WEB_CLIENT:                  # signed up from the website: there is no assistant to go back to
        with db.conn() as conn:
            conn.execute("DELETE FROM mcp_auth_requests WHERE id = %s", (rid,))
        return _page(request, "leaving", target=flow["redirect_uri"], client="FURP", wanted_news=subscribe,
                     newsletter_url=store.text_setting("newsletter_url") if subscribe else "", joined=alliance_wanted, ready=True)
    return _leave(request, flow, user["id"], newsletter_url=store.text_setting("newsletter_url") if subscribe else "",
                  wanted_news=subscribe, joined=alliance_wanted)


def _with(uri: str, params: dict, state: str | None) -> str:
    """The address back to the assistant. `state` (raw_state above) is appended as it is, never through urlencode."""
    q = urlencode(params) + ("" if state is None else "&state=" + state)
    return uri + ("&" if urlsplit(uri).query else "?") + q


# --- tokens -------------------------------------------------------------------------------------

def _issue(conn, client_id: str, user_id: int, family: str) -> JSONResponse:
    access, refresh = "fat_" + secrets.token_urlsafe(32), "frt_" + secrets.token_urlsafe(32)
    for token, kind, seconds in ((access, "access", ACCESS_SECONDS), (refresh, "refresh", REFRESH_DAYS * 86400)):
        conn.execute("""INSERT INTO mcp_tokens (token_hash, kind, client_id, user_id, family, expires_at)
                        VALUES (%s,%s,%s,%s,%s, now() + make_interval(secs => %s))""",
                     (_hash(token), kind, client_id, user_id, family, seconds))
    return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_SECONDS,
                         "refresh_token": refresh, "scope": "furp:read"}, headers=CORS)


@router.post("/token", include_in_schema=False)
async def token(request: Request):
    if store.over(f"tok:{_ip(request)}", 60, 120):          # assistants' servers share addresses: generous
        return _err("temporarily_unavailable", "Too many token requests.", 429)
    form = await _form(request)
    grant, client_id = form.get("grant_type"), form.get("client_id", "")
    with db.conn() as conn:
        store.ensure(conn)
        if grant == "authorization_code":
            row = conn.execute("""UPDATE mcp_codes SET used_at = now() WHERE code_hash = %s AND used_at IS NULL
                                  AND expires_at > now() RETURNING *""", (_hash(form.get("code", "")),)).fetchone()
            verifier = form.get("code_verifier", "")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if not row or row["client_id"] != client_id or row["redirect_uri"] != form.get("redirect_uri") \
                    or not 43 <= len(verifier) <= 128 or not hmac.compare_digest(challenge, row["challenge"]):
                return _err("invalid_grant", "The code is wrong, used or expired.")
            return _issue(conn, client_id, row["user_id"], secrets.token_urlsafe(16))
        if grant == "refresh_token":
            row = conn.execute("SELECT * FROM mcp_tokens WHERE token_hash = %s AND kind = 'refresh'",
                               (_hash(form.get("refresh_token", "")),)).fetchone()
            if not row or row["client_id"] != client_id:
                return _err("invalid_grant", "Unknown refresh token.")
            used = conn.execute("""UPDATE mcp_tokens SET revoked_at = now() WHERE token_hash = %s AND revoked_at IS NULL
                                   AND expires_at > now() RETURNING 1""", (row["token_hash"],)).fetchone()
            if not used:                                   # a refresh token used twice: end the whole chain
                conn.execute("UPDATE mcp_tokens SET revoked_at = now() WHERE family = %s AND revoked_at IS NULL", (row["family"],))
                return _err("invalid_grant", "That refresh token was already used or has expired.")
            return _issue(conn, client_id, row["user_id"], row["family"])
    return _err("unsupported_grant_type", "authorization_code or refresh_token.")


@router.post("/revoke", include_in_schema=False)
async def revoke(request: Request):
    form = await _form(request)
    with db.conn() as conn:
        store.ensure(conn)
        conn.execute("""UPDATE mcp_tokens SET revoked_at = now() WHERE revoked_at IS NULL AND family IN
                        (SELECT family FROM mcp_tokens WHERE token_hash = %s)""", (_hash(form.get("token", "")),))
    return Response(status_code=200, headers=CORS)


def bearer_user(request: Request) -> tuple[dict | None, str | None]:
    """(account, client id) for a valid access token, else (None, None)."""
    scheme, _, value = (request.headers.get("authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or not value or len(value) > 200:
        return None, None
    with db.conn() as conn:
        store.ensure(conn)
        row = conn.execute("""SELECT u.*, t.client_id AS mcp_client FROM mcp_tokens t JOIN users u ON u.id = t.user_id
                              WHERE t.token_hash = %s AND t.kind = 'access' AND t.revoked_at IS NULL AND t.expires_at > now()""",
                           (_hash(value.strip()),)).fetchone()
        if not row or row["status"] != "active" or store.blocked(conn, row["id"]):
            return None, None
    return row, row["mcp_client"]


def challenge_header(path: str = "/mcp") -> str:
    suffix = "/mcp" if path.rstrip("/").endswith("/mcp") else ""
    return (f'Bearer realm="FURP", error_description="{NOTICE}", '
            f'resource_metadata="{BASE}/.well-known/oauth-protected-resource{suffix}"')
