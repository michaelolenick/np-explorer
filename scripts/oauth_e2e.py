#!/usr/bin/env python3
"""The connector's sign-in, end to end, as Gemini, Claude and ChatGPT do it: register (DCR), authorize with PKCE, Allow, token, a tool call,
refresh. The `state` must come back byte for byte (owner, 2026-12-25). tests/test_oauth_state.py runs it on the code; this runs it on the live site:

    PYTHONPATH=. .venv/bin/python scripts/oauth_e2e.py            # needs .env (DATABASE_URL); prints one line per round trip, exit 1 on any failure

No password and no Google account is used: the sign-in step is done in the database, for a throwaway account removed at the end."""
from __future__ import annotations

import base64
import hashlib
import html
import http.client
import json
import random
import re
import secrets
import string
import sys
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

URLSAFE = string.ascii_letters + string.digits + "-_"
RESOURCE = "https://mcp.furp.org/mcp"
CLIENTS = {
    "Gemini": "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-e2etest",
    "Claude": "https://claude.ai/api/mcp/auth_callback",
    "ChatGPT": "https://chatgpt.com/connector_platform_oauth_redirect",
}
TEST_NAME = "FURP e2e "


def text(n: int, alphabet: str = URLSAFE) -> str:
    r = random.Random(n)
    return "".join(r.choice(alphabet) for _ in range(n))


def states() -> dict[str, str]:
    """name -> the state as written in the address (raw)."""
    b64 = base64.b64encode(bytes(range(256)) * 4).decode()                      # 1,368 characters, with + / and =
    return {
        "short url-safe": text(43),
        "Google's size, 1058": "AMskz5" + text(1052),
        "just past the old cut, 601": text(601),
        "- _ at both ends": "-_" + text(1100) + "_-",
        "base64 with raw + / =": b64,
        "base64, percent-encoded": quote(b64, safe=""),
        "lower-case escapes": quote(b64[:400], safe="").replace("%2B", "%2b").replace("%2F", "%2f").replace("%3D", "%3d"),
        "ends in ==": text(1022) + "==",
        "JSON-like, dots and tildes": quote('{"a":"b c&d=e","n":1}', safe="") + ".~." + text(200),
        "4000 characters": text(4000),
        "7000 characters": text(7000),
    }


class Live:
    """Raw HTTPS requests: no library gets to tidy the address."""

    def __init__(self) -> None:
        self.cookies: dict[str, str] = {}
        self.conns: dict[str, http.client.HTTPSConnection] = {}

    def __call__(self, method: str, url: str, form: dict | None = None, js=None, bearer: str = "") -> tuple[int, dict, str]:
        host, _, path = url.removeprefix("https://").partition("/")
        head = {"User-Agent": "furp-oauth-e2e", "Accept": "application/json, text/event-stream, text/html"}
        if host == "furp.org" and self.cookies:
            head["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if bearer:
            head["Authorization"] = "Bearer " + bearer
        body = None
        if form is not None:
            body, head["Content-Type"] = urlencode(form), "application/x-www-form-urlencoded"
        if js is not None:
            body, head["Content-Type"] = json.dumps(js), "application/json"
        for attempt in (0, 1):
            c = self.conns.setdefault(host, http.client.HTTPSConnection(host, timeout=40))
            try:
                c.request(method, "/" + path, body, head)
                r = c.getresponse()
                out = r.read().decode("utf-8", "replace")
                break
            except (http.client.HTTPException, ConnectionError):
                c.close()
                del self.conns[host]
                if attempt:
                    raise
        for k, v in r.getheaders():
            if k.lower() == "set-cookie" and host == "furp.org":
                name, _, value = v.split(";")[0].partition("=")
                self.cookies[name] = value
        return r.status, {k.lower(): v for k, v in r.getheaders()}, out


def register(send, name: str) -> str:
    code, _, body = send("POST", "https://mcp.furp.org/register", js={
        "client_name": TEST_NAME + name, "redirect_uris": [CLIENTS[name]], "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none", "scope": "furp:read"})
    got = json.loads(body)
    assert code == 201 and got["redirect_uris"] == [CLIENTS[name]] and got["token_endpoint_auth_method"] == "none", (code, body[:200])
    return got["client_id"]


def round_trip(send, sign_in, client_id: str, redirect: str, state: str | None, decision: str = "allow") -> dict:
    """One connection. Asserts the address the browser is sent to, and returns the tokens."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = (f"https://furp.org/oauth/authorize?response_type=code&client_id={client_id}&redirect_uri={quote(redirect, safe='')}&scope=furp:read"
           f"&resource={quote(RESOURCE, safe='')}&code_challenge={challenge}&code_challenge_method=S256" + ("" if state is None else "&state=" + state))
    code, head, body = send("GET", url)
    assert code == 303, (code, body[:300])
    rid = parse_qs(urlsplit(head["location"]).query)["r"][0]
    sign_in(rid)
    code, _, page = send("GET", "https://furp.org/oauth/authorize?r=" + rid)
    assert code == 200, code
    if "Returning you to" not in page:                     # a client still connected is not asked again
        assert f"Allow {TEST_NAME}" in page, page[:300]
        code, _, page = send("POST", "https://furp.org/oauth/consent", form={"r": rid, "decision": decision})
        assert code == 200, code
    target = html.unescape(re.search(r'class="explain-btn" href="([^"]*)"', page)[1])
    assert html.unescape(re.search(r'http-equiv="refresh" content="0;url=([^"]*)"', page)[1]) == target
    base, _, query = target.partition("?")
    assert base == redirect
    pairs = [x.partition("=") for x in query.split("&")]
    back = [v for k, _, v in pairs if k == "state"]
    assert back == ([] if state is None else [state]), f"state changed: sent {len(state or '')} characters, got {[len(x) for x in back]}"
    assert parse_qs(query, keep_blank_values=True).get("state", [None])[0] == (None if state is None else parse_qs("state=" + state, keep_blank_values=True)["state"][0])
    q = {k: unquote(v) for k, _, v in pairs if k != "state"}
    assert q["iss"] == "https://mcp.furp.org"
    if decision != "allow":
        assert q["error"] == "access_denied" and "code" not in q
        return {}
    form = {"grant_type": "authorization_code", "code": q["code"], "client_id": client_id, "redirect_uri": redirect}
    code, _, body = send("POST", "https://mcp.furp.org/token", form={**form, "code_verifier": verifier, "resource": RESOURCE})
    assert code == 200, body[:200]
    code, _, _ = send("POST", "https://mcp.furp.org/token", form={**form, "code_verifier": verifier})
    assert code == 400                                    # a code works once
    return json.loads(body)


def wrong_verifier(send, sign_in, client_id: str, redirect: str) -> None:
    """PKCE is really checked: a good code with another verifier gets nothing."""
    keep = secrets.token_urlsafe
    challenge = base64.urlsafe_b64encode(hashlib.sha256(keep(48).encode()).digest()).rstrip(b"=").decode()
    _, head, _ = send("GET", f"https://furp.org/oauth/authorize?response_type=code&client_id={client_id}&redirect_uri={quote(redirect, safe='')}"
                             f"&code_challenge={challenge}&code_challenge_method=S256&state=x")
    rid = parse_qs(urlsplit(head["location"]).query)["r"][0]
    sign_in(rid)
    _, _, page = send("GET", "https://furp.org/oauth/authorize?r=" + rid)
    if "Returning you to" not in page:
        _, _, page = send("POST", "https://furp.org/oauth/consent", form={"r": rid, "decision": "allow"})
    code = parse_qs(urlsplit(html.unescape(re.search(r'class="explain-btn" href="([^"]*)"', page)[1])).query)["code"][0]
    status, _, _ = send("POST", "https://mcp.furp.org/token", form={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                                                    "redirect_uri": redirect, "code_verifier": keep(48)})
    assert status == 400, status


def use(send, client_id: str, tokens: dict) -> int:
    """The token opens the connector; refreshing gives a new one that works too. Returns the number of tools."""
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    code, _, body = send("POST", RESOURCE, js=rpc, bearer=tokens["access_token"])
    assert code == 200, (code, body[:200])
    n = len(json.loads(body)["result"]["tools"])
    code, _, body = send("POST", "https://mcp.furp.org/token", form={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                                                                      "client_id": client_id})
    assert code == 200, body[:200]
    code, _, _ = send("POST", RESOURCE, js=rpc, bearer=json.loads(body)["access_token"])
    assert code == 200 and n
    return n


class Account:
    """A throwaway account; sign_in marks a pending request as signed in by it, which is what a password or Google sign-in does."""

    def __init__(self, db) -> None:
        self.db, self.email = db, f"e2e-oauth-{secrets.token_hex(5)}@example.org"
        with db.conn() as conn:
            self.id = conn.execute("INSERT INTO users (email, name, auth_method, status) VALUES (%s, 'OAuth test', 'password', 'active') RETURNING id",
                                   (self.email,)).fetchone()["id"]

    def sign_in(self, rid: str) -> None:
        with self.db.conn() as conn:
            assert conn.execute("UPDATE mcp_auth_requests SET user_id = %s WHERE id = %s RETURNING 1", (self.id, rid)).fetchone()

    def close(self) -> None:
        with self.db.conn() as conn:
            for t in ("mcp_tokens", "mcp_codes", "mcp_calls", "mcp_auth_requests"):
                conn.execute(f"DELETE FROM {t} WHERE user_id = %s", (self.id,))
            conn.execute("DELETE FROM mcp_clients WHERE name LIKE %s AND client_id NOT IN (SELECT client_id FROM mcp_tokens)", (TEST_NAME + "%",))
            conn.execute("DELETE FROM users WHERE id = %s AND email = %s", (self.id, self.email))


def main() -> int:
    from app import db
    db.pool.open(wait=True)
    me, send, failed, n = Account(db), Live(), 0, 0
    try:
        for name, redirect in CLIENTS.items():
            cid, tokens = register(send, name), {}
            jobs = [(k, lambda s=s: round_trip(send, me.sign_in, cid, redirect, s)) for k, s in states().items()]
            jobs += [("no state at all", lambda: round_trip(send, me.sign_in, cid, redirect, None))]
            jobs += [("wrong PKCE verifier refused", lambda: wrong_verifier(send, me.sign_in, cid, redirect))]
            for label, job in jobs:
                n += 1
                try:
                    tokens = job() or tokens
                    print(f"PASS  {name:<8} {label}")
                except Exception as e:  # noqa: BLE001 - every case is reported
                    failed += 1
                    print(f"FAIL  {name:<8} {label}: {type(e).__name__}: {str(e)[:200]}")
            for label, job in (("token, tools, refresh", lambda: use(send, cid, tokens)),
                               ("Cancel returns the state too", lambda: _cancel(send, me, db, cid, redirect))):
                n += 1
                try:
                    job()
                    print(f"PASS  {name:<8} {label}")
                except Exception as e:  # noqa: BLE001
                    failed += 1
                    print(f"FAIL  {name:<8} {label}: {type(e).__name__}: {str(e)[:200]}")
    finally:
        me.close()
    print(f"{n - failed} of {n} passed")
    return 1 if failed else 0


def _cancel(send, me: Account, db, cid: str, redirect: str) -> None:
    with db.conn() as conn:                                # disconnected, so the Allow page is shown again
        conn.execute("UPDATE mcp_tokens SET revoked_at = now() WHERE client_id = %s", (cid,))
    round_trip(send, me.sign_in, cid, redirect, states()["Google's size, 1058"], decision="deny")


if __name__ == "__main__":
    sys.exit(main())
