"""Search keeps giving results when the AI that reads questions is out (owner, 2026-12-24)."""
import httpx
import pytest

from app import aliases, ask, db, llm_fallback, main, nl_health, openrouter_gate, plain_words


@pytest.mark.parametrize("question, name", [
    ("Who is on the board of the Metropolitan Museum of Art", "Metropolitan Museum of Art"),
    ("Who lobbies for Pfizer?", "Pfizer"),
    ("which nonprofits lobby congress about housing?", "congress housing"),
    ("What grants did the Lilly Endowment make to universities in 2023", "Lilly Endowment"),
])
def test_the_name_in_the_question(monkeypatch, question, name):
    monkeypatch.setattr(aliases, "hints", lambda q: [])
    assert plain_words.subject(question) == name


def test_a_known_name_wins(monkeypatch):
    monkeypatch.setattr(aliases, "hints", lambda q: [{"text": "mayo clinic"}, {"text": "mayo"}])
    assert plain_words.subject("how much does the ceo of the mayo clinic make") == "mayo clinic"


@pytest.mark.parametrize("status", [402, 403, 429, 500])
def test_a_dead_key_gives_results_not_an_error(monkeypatch, status):
    """The backup model uses the same OpenRouter key, so a used-up key stops both."""
    from fastapi.testclient import TestClient
    if db.pool.closed:
        db.pool.open(wait=True)
    monkeypatch.setattr(openrouter_gate, "client_may_use_ai", lambda r: True)
    monkeypatch.setattr(ask, "translate_enabled", lambda: True)
    monkeypatch.setattr(ask, "_shared_get", lambda k: None)
    monkeypatch.setattr(nl_health, "note", lambda *a, **k: None)
    monkeypatch.setattr(ask, "translate_post", lambda p, t: httpx.Response(status, json={}, request=httpx.Request("POST", "https://x")))
    monkeypatch.setattr(llm_fallback, "retry", lambda *a, **k: {"body": None, "note": None, "error": "every model failed"})
    seen = {}
    monkeypatch.setattr(main.analytics, "search", lambda request, q, *a, **k: seen.update(k, q=q))
    q = f"how much did the ceo of the mayo clinic make in 20{status % 10}1"
    r = TestClient(main.app).get("/search", params={"q": q}, follow_redirects=False)
    assert r.status_code == 200 and "planner could not" not in r.text and "plain search for" in r.text
    assert "MAYO CLINIC" in r.text.upper().split("PLAIN SEARCH FOR", 1)[1]
    assert seen["reason"] == "unavailable" and seen["q"] == q          # still counted as a failure in the daily text


def test_spend_finds_spent(monkeypatch):
    from app import boards
    monkeypatch.setattr(boards, "meta", lambda: {b.slug: {"n_rows": 1} for b in boards.BOARDS})
    got = plain_words.leaderboards("Which charities spend the most on fundraising?")
    assert got[0]["slug"] == "fundraising-expenses"
