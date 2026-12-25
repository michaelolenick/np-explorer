"""The assistant's `state` comes back byte for byte, for Gemini, Claude and ChatGPT (owner, 2026-12-25). Google's encrypted state is over 1,050
characters; a 600-character cut broke every Gemini connection. The same flow runs on the live site with scripts/oauth_e2e.py."""
import importlib.util
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import accounts, db, main, mcp_oauth, mcp_store

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("oauth_e2e", ROOT / "scripts" / "oauth_e2e.py")
e2e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e2e)


@pytest.fixture(scope="module")
def me():
    db.pool.open(wait=True)
    with db.conn() as conn:
        mcp_store.ensure(conn)
    account = e2e.Account(db)
    yield account
    account.close()


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setattr(mcp_store, "over", lambda *a, **k: False)       # the hourly limits have their own tests
    c = TestClient(main.app, base_url="https://furp.org", follow_redirects=False)

    def go(method, url, form=None, js=None, bearer=""):
        r = c.request(method, url, data=form, json=js, headers={"authorization": f"Bearer {bearer}"} if bearer else {})
        assert "state=" not in url or r.request.url.raw_path.decode().endswith(url.partition("&state=")[2])     # the test client sent it as written
        return r.status_code, {k.lower(): v for k, v in r.headers.items()}, r.text
    return go


@pytest.mark.parametrize("name", e2e.CLIENTS)
def test_every_state_comes_back_exactly(name, me, send):
    cid, redirect = e2e.register(send, name), e2e.CLIENTS[name]
    for state in [*e2e.states().values(), "", None]:
        tokens = e2e.round_trip(send, me.sign_in, cid, redirect, state)
    e2e.wrong_verifier(send, me.sign_in, cid, redirect)
    assert e2e.use(send, cid, tokens) > 5
    e2e._cancel(send, me, db, cid, redirect)


def test_the_states_cover_what_google_sends():
    s = e2e.states().values()
    assert sum(len(x) > 1000 for x in s) >= 6
    for ch in "-_+/=%":
        assert any(ch in x for x in s), ch


def test_through_google_sign_in(monkeypatch, me, send):
    """The whole browser path: our own Google sign-in has its own state, which must not touch the assistant's."""
    class Answer:
        status_code = 200

        def __init__(self, body):
            self.json = lambda: body
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "x")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "y")
    monkeypatch.setattr(accounts.httpx, "post", lambda *a, **k: Answer({"access_token": "t"}))
    monkeypatch.setattr(accounts.httpx, "get", lambda *a, **k: Answer({"email": me.email, "email_verified": True, "name": "T"}))
    monkeypatch.setattr(mcp_oauth.signups, "backup", lambda *a, **k: None)

    def google(rid):
        code, head, _ = send("GET", f"https://furp.org/oauth/google?r={rid}")
        own = parse_qs(urlsplit(head["location"]).query)["state"][0]
        code, head, _ = send("GET", f"https://furp.org/auth/google/callback?code=c&state={own}")
        assert code == 303 and head["location"].endswith(rid)
    cid = e2e.register(send, "Gemini")
    assert e2e.round_trip(send, google, cid, e2e.CLIENTS["Gemini"], e2e.states()["Google's size, 1058"])["access_token"]


def test_unsafe_bytes_cannot_break_the_page():
    class R:
        scope = {"query_string": b"a=1&state=x\"><script>\xc3\xa9 y'&b=2"}
    assert mcp_oauth.raw_state(R) == "x%22%3E%3Cscript%3E%C3%A9%20y'"


def test_nothing_shortens_what_the_assistant_sent():
    code = (ROOT / "app/mcp_oauth.py").read_text()
    assert not re.search(r"(state|resource|challenge|redirect_uri)\"?\]?\[:\d+\]", code)
