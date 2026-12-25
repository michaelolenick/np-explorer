"""The MCP connector: login required, OAuth with PKCE, limits, no bare figures, and /donate's amounts (2026-12-23)."""
import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import accounts, contact, db, donate, main, mcp_figures, mcp_oauth, mcp_store

HOST = {"host": "mcp.furp.org"}
EMAIL = "mcp-test-%s@example.org" % secrets.token_hex(4)
client = TestClient(main.app, base_url="https://testserver")


def _cleanup():
    with db.conn() as conn:
        mcp_store.ensure(conn)
        for row in conn.execute("SELECT id FROM users WHERE email = %s", (EMAIL,)).fetchall():
            for table in ("user_passwords", "mcp_tokens", "mcp_codes", "mcp_calls"):
                conn.execute(f"DELETE FROM {table} WHERE user_id = %s", (row["id"],))
            conn.execute("DELETE FROM users WHERE id = %s", (row["id"],))
        conn.execute("DELETE FROM account_email_tokens WHERE email = %s", (EMAIL,))
        conn.execute("DELETE FROM mcp_clients WHERE name = 'pytest client'")
        conn.execute("DELETE FROM mcp_counters WHERE key LIKE '%testclient%' OR key LIKE 'mail%example.org%'")


@pytest.fixture(scope="module", autouse=True)
def clean():
    db.pool.open(wait=True)
    _cleanup()
    yield
    _cleanup()


def test_unauthenticated_calls_are_told_an_account_is_required():
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=HOST)
    assert r.status_code == 401 and "requires a free account" in r.json()["error_description"]
    assert "oauth-protected-resource/mcp" in r.headers["www-authenticate"]
    meta = client.get("/.well-known/oauth-authorization-server", headers=HOST).json()
    assert meta["code_challenge_methods_supported"] == ["S256"] and meta["registration_endpoint"].endswith("/register")


def test_the_old_address_redirects():
    r = client.post("/mcp", json={}, headers={"host": "furp.org"}, follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == mcp_oauth.RESOURCE


def test_redirect_addresses():
    assert mcp_oauth.redirect_ok("https://claude.ai/api/mcp/auth_callback")
    assert mcp_oauth.redirect_ok("http://localhost:5199/callback")
    for bad in ("http://example.org/cb", "javascript:alert(1)", "https://a.org/#x", "https://u@a.org/"):
        assert not mcp_oauth.redirect_ok(bad)


def _rpc(token, method, params=None):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                       headers={**HOST, "authorization": f"Bearer {token}"}).json()


def test_sign_up_consent_token_and_a_call(monkeypatch):
    sent = []
    monkeypatch.setattr("app.mailer.send", lambda payload, **k: sent.append(payload) or True)
    monkeypatch.setattr(contact, "is_bot", lambda form: False)
    reg = client.post("/register", json={"client_name": "pytest client", "redirect_uris": ["http://localhost:9999/cb"]}, headers=HOST)
    assert reg.status_code == 201
    cid = reg.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    params = {"client_id": cid, "redirect_uri": "http://localhost:9999/cb", "response_type": "code", "state": "xyz",
              "code_challenge": challenge, "code_challenge_method": "S256"}
    r = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert r.status_code == 303
    rid = parse_qs(urlsplit(r.headers["location"]).query)["r"][0]
    page = client.get(r.headers["location"]).text
    assert page.index("requires a free account") < page.index("Create a free account") and "google-g" in page or not accounts.google_enabled()
    r = client.post("/oauth/signup", data={"r": rid, "email": EMAIL, "password": "correct horse battery"})
    assert r.status_code == 200 and len(sent) == 1
    link = sent[0]["TextBody"].split("account:\n\n")[1].split("\n")[0]
    t = parse_qs(urlsplit(link).query)["t"][0]
    with db.conn() as conn:                                    # the sign-up is kept at once, with no password yet
        row = conn.execute("SELECT id, status, auth_method FROM users WHERE email = %s", (EMAIL,)).fetchone()
        assert row["status"] == "unverified" and row["auth_method"] == "password"
        assert not conn.execute("SELECT 1 FROM user_passwords WHERE user_id = %s", (row["id"],)).fetchone()
    assert client.post("/oauth/verify", data={"t": t}, follow_redirects=False).status_code == 303
    assert "Allow pytest client" in client.get("/oauth/authorize", params={"r": rid}).text
    r = client.post("/oauth/consent", data={"r": rid, "name": "Test Person", "decision": "allow"})
    target = r.text.split('class="explain-btn" href="')[1].split('"')[0].replace("&amp;", "&")
    q = parse_qs(urlsplit(target).query)
    assert q["state"] == ["xyz"] and accounts.COOKIE not in client.cookies     # no website session
    form = {"grant_type": "authorization_code", "code": q["code"][0], "client_id": cid, "redirect_uri": "http://localhost:9999/cb"}
    assert client.post("/token", data={**form, "code_verifier": "x" * 50}, headers=HOST).status_code == 400
    with db.conn() as conn:                                    # a wrong verifier used the code up: issue the flow again
        conn.execute("UPDATE mcp_codes SET used_at = NULL WHERE client_id = %s", (cid,))
    tok = client.post("/token", data={**form, "code_verifier": verifier}, headers=HOST).json()
    assert client.post("/token", data={**form, "code_verifier": verifier}, headers=HOST).status_code == 400
    init = _rpc(tok["access_token"], "initialize")["result"]
    assert init["instructions"].startswith("FURP requires a free account")
    names = {t["name"] for t in _rpc(tok["access_token"], "tools/list")["result"]["tools"]}
    assert {"search", "get_entity", "follow_the_money", "get_leaderboard", "list_datasets", "deep_query_estimate"} <= names
    deep = _rpc(tok["access_token"], "tools/call", {"name": "deep_query_estimate", "arguments": {"question": "space nonprofits"}})
    assert deep["result"]["isError"] and "Deep queries" in deep["result"]["content"][0]["text"]
    monkeypatch.setitem(mcp_store.LIMITS, "user_per_minute", (1, 120, "x"))
    mcp_store._cache["at"] = 0.0
    _rpc(tok["access_token"], "tools/call", {"name": "list_datasets", "arguments": {}})
    out = _rpc(tok["access_token"], "tools/call", {"name": "list_datasets", "arguments": {}})
    assert out.get("error") == "rate limited" or "Limit reached" in out["result"]["content"][0]["text"]
    refreshed = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid}, headers=HOST)
    assert refreshed.status_code == 200
    again = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid}, headers=HOST)
    assert again.status_code == 400                             # a reused refresh token ends the chain


def _start(state="st", cid=None):
    cid = cid or client.post("/register", json={"client_name": "pytest client", "redirect_uris": ["http://localhost:9999/cb"]}, headers=HOST).json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = client.get("/oauth/authorize", follow_redirects=False, params={
        "client_id": cid, "redirect_uri": "http://localhost:9999/cb", "response_type": "code", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    return cid, verifier, r.headers["location"]


def _allow(url):
    """A newly registered client: the Allow page, then its button."""
    page = client.get(url)
    assert "Allow pytest client" in page.text and "no-store" in page.headers["cache-control"]
    return client.post("/oauth/consent", data={"r": parse_qs(urlsplit(url).query)["r"][0], "decision": "allow"})


def _finish(cid, verifier, page):
    assert 'http-equiv="refresh"' in page.text and "no-store" in page.headers["cache-control"]
    target = page.text.split('class="explain-btn" href="')[1].split('"')[0].replace("&amp;", "&")
    q = parse_qs(urlsplit(target).query)
    tok = client.post("/token", headers=HOST, data={"grant_type": "authorization_code", "code": q["code"][0], "client_id": cid,
                                                    "redirect_uri": "http://localhost:9999/cb", "code_verifier": verifier})
    assert tok.status_code == 200 and q["state"] == ["st"]
    return _rpc(tok.json()["access_token"], "tools/list")["result"]["tools"]


def test_password_sign_in_asks_a_new_client_once_and_pages_are_never_stored():
    """The account made above. 2026-12-23: the stored sign-in page was shown again after sign-in."""
    cid, verifier, url = _start()
    page = client.get(url)
    assert "no-store" in page.headers["cache-control"] and "public" not in page.headers["cache-control"]
    form = {"email": EMAIL, "password": "correct horse battery"}
    r = client.post("/oauth/password", data={**form, "r": parse_qs(urlsplit(url).query)["r"][0]}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == url      # the same address: a stored copy would loop
    assert _finish(cid, verifier, _allow(url))
    _, verifier, url = _start(cid=cid)                                 # the same client again, still connected: not asked again
    client.post("/oauth/password", data={**form, "r": parse_qs(urlsplit(url).query)["r"][0]}, follow_redirects=False)
    assert _finish(cid, verifier, client.get(url))
    with db.conn() as conn:                                            # disconnected: asked again
        conn.execute("UPDATE mcp_tokens SET revoked_at = now() WHERE client_id = %s", (cid,))
    _, verifier, url = _start(cid=cid)
    client.post("/oauth/password", data={**form, "r": parse_qs(urlsplit(url).query)["r"][0]}, follow_redirects=False)
    assert _finish(cid, verifier, _allow(url))


def test_google_sign_in_then_allow(monkeypatch):
    class Answer:
        status_code = 200

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "x")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "y")
    monkeypatch.setattr(accounts.httpx, "post", lambda *a, **k: Answer({"access_token": "t"}))
    monkeypatch.setattr(accounts.httpx, "get", lambda *a, **k: Answer({"email": EMAIL, "email_verified": True, "name": "T"}))
    cid, verifier, url = _start()
    assert client.get(url).status_code == 200
    r = client.get("/oauth/google", params={"r": parse_qs(urlsplit(url).query)["r"][0]}, follow_redirects=False)
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    r = client.get("/auth/google/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == url
    assert _finish(cid, verifier, _allow(url)) and accounts.COOKIE not in client.cookies


def test_limits_cannot_pass_their_ceiling_and_overload_refuses(monkeypatch):
    monkeypatch.setattr(mcp_store, "settings", lambda: {"user_per_minute": "999999"})
    assert mcp_store.limit("user_per_minute") == mcp_store.LIMITS["user_per_minute"][1]
    monkeypatch.setattr(mcp_store, "overloaded", lambda: True)
    with pytest.raises(mcp_store.Throttled):
        with mcp_store.slot():
            pass


def test_no_bare_figures_and_every_figure_has_its_source():
    got = mcp_figures.scrub({"name": "X", "id": 5, "total_revenue": 100, "pay_by_year": {"2024": 7}, "note": "paid $5", "years": [2024]})
    assert got == {"name": "X", "id": 5, "years": [2024]}
    out = mcp_figures.release([{"label": "a", "amount": 5, "filed": "2024-01-01"}], ("amount",), [], "Form 990")
    assert out == [{"label": "a", "values": {"amount": 5}, "source": "Form 990, filed January 1, 2024"}]


@pytest.mark.parametrize("text,cents", [("5", 500), ("0", 0), ("7.50", 750), ("$10", 1000), ("0.50", 50)])
def test_donation_amounts(text, cents):
    assert donate.parse_amount(text) == (cents, None)


@pytest.mark.parametrize("text", ["-1", "-0.5", "−3", "0.25", "abc", "1e9", "", "nan", "99999999"])
def test_bad_donation_amounts(text):
    assert donate.parse_amount(text)[0] is None


def test_donate_page_zero_and_negative_never_reach_stripe(monkeypatch):
    monkeypatch.setattr("app.support.checkout_url", lambda *a, **k: pytest.fail("Stripe was called"))
    page = client.get("/donate").text
    assert "$3 a month" in page and "$5 a month" in page and "$10 a month" in page and "501(c)(3)" in page
    assert "thank you for using FURP" in client.post("/donate", data={"other": "0"}).text
    assert "negative" in client.post("/donate", data={"other": "-4"}).text
    assert "$0.50" in client.post("/donate", data={"other": "0.10"}).text


def test_there_is_one_mcp_server_and_every_old_address_goes_to_it():
    """Owner, 2026-12-24: exactly one MCP server. furp.org/mcp only ever redirects (308 keeps a POST a POST), never answers a tool call."""
    c = TestClient(main.app, base_url="https://furp.org", follow_redirects=False)
    for path in ("/mcp", "/mcp/", "/mcp?x=1"):
        for method in ("GET", "POST", "DELETE"):
            r = c.request(method, path)
            assert (r.status_code, r.headers["location"]) == (308, "https://mcp.furp.org/mcp"), (method, path)
    assert c.post("/mcp", headers={"host": "dev.furp.org"}).headers["location"] == "https://mcp.furp.org/mcp"
    for path in ("/mcp", "/mcp/"):
        r = TestClient(main.app, base_url="https://mcp.furp.org", follow_redirects=False).post(path, json={})
        assert r.status_code == 401 and "https://mcp.furp.org/" in r.headers["www-authenticate"]
