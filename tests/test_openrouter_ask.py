"""2026-12-12: the approval email says why, the approval page is owner-only, and crawlers / clients that never ran
JavaScript get no AI call from the plain-English question endpoint."""
from types import SimpleNamespace

from app import ask, mailer, openrouter_gate as gate


def _req(ua, cookies=None, headers=None):
    h = {"user-agent": ua, "accept-language": "en-US", "sec-fetch-mode": "navigate", **(headers or {})}
    return SimpleNamespace(headers=h, cookies=cookies or {}, state=SimpleNamespace(), client=SimpleNamespace(host="203.0.113.9"))


CHROME = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


def test_googlebot_never_gets_ai_even_with_the_cookie():
    r = _req("Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)", {gate.JS_COOKIE: "1"})
    assert not gate.client_may_use_ai(r)


def test_a_browser_needs_the_javascript_cookie():
    assert not gate.client_may_use_ai(_req(CHROME))
    assert gate.client_may_use_ai(_req(CHROME, {gate.JS_COOKIE: "1"}))


def test_parse_makes_no_model_call_for_a_client_without_javascript(monkeypatch):
    calls = []
    monkeypatch.setattr(ask, "post", lambda **kw: calls.append(kw))
    monkeypatch.setattr(ask, "search_enabled", lambda: True)
    tok = gate.ai_ok.set(False)
    try:
        out = ask.parse("which hospitals paid their ceo more than a million dollars in ohio last year??", "198.51.100.7")
    finally:
        gate.ai_ok.reset(tok)
    assert out["intent"] == "unknown" and out["reason"] == "no-ai-for-bots" and not calls


def test_the_approval_email_says_why_and_links_to_the_owner_page(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENROUTER_APPROVAL_DIR", str(tmp_path))
    sent = []
    monkeypatch.setattr(mailer, "send", lambda m: sent.append(m) or True)
    assert gate.ask_owner("the daily cap was reached", "40 questions could not be read by the first model", "most frequent: x")
    body = sent[0]["TextBody"]
    assert "WHY THIS ONE: 40 questions" in body and "WHY FURP USES OPENROUTER AT ALL" in body
    assert "/admin/openrouter" in body and "Google" in body


def test_the_approval_page_sends_a_visitor_to_google_and_hides_from_others():
    from fastapi.testclient import TestClient
    from app import db
    db.pool.open(wait=True)
    from app.main import app
    c = TestClient(app, follow_redirects=False)
    r = c.get("/admin/openrouter")
    assert r.status_code == 303 and ("/auth/google" in r.headers["location"] or "/login" in r.headers["location"])
