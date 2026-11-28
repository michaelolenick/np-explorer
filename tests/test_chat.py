"""FURP as a chatbot (app/chat.py): follow-ups lean on the last subject; the list lives in the visitor's cookie."""
import types

from starlette.testclient import TestClient

from app import chat, company_route, db, main

db.pool.open(wait=True)

client = TestClient(main.app)


def _req(turns=None):
    r = types.SimpleNamespace(cookies={}, state=types.SimpleNamespace())
    if turns:
        r.cookies[chat.COOKIE] = chat._enc(turns)
    return r


def _turn(kind, id_, name, topic="", q="x"):
    import time
    return {"q": q, "k": kind, "id": id_, "n": name, "t": topic, "a": "brief", "ts": int(time.time())}


def test_cookie_round_trip_and_cap():
    turns = [_turn("company", str(i), "Name " + "x" * 60, q="q" * 100) for i in range(40)]
    r = _req(turns[-12:])
    got = chat.load(r)
    assert len(got) <= chat.MAX_TURNS and got[-1]["id"] == "39"
    assert len(chat._enc(turns)) <= chat.MAX_COOKIE


def test_followup_about_the_company_just_discussed():
    walmart = company_route.major_match("walmart")
    assert walmart
    r = _req([_turn("company", walmart["cik"], walmart["name"], "competitors")])
    fu = chat.followup(r, "what are their concerns from their s1")
    assert fu and fu["go"].startswith(f"/s1/{walmart['cik']}?") and "topic=risks" in fu["go"]
    fu = chat.followup(r, "and their competitors?")
    assert "topic=competitors" in fu["go"]


def test_pronoun_is_replaced_by_the_subject():
    r = _req([_turn("org", "123456789", "Example Foundation")])
    fu = chat.followup(r, "who are their top paid employees")
    assert fu["q"] == "who are Example Foundation’s top paid employees"


def test_new_subject_or_no_conversation_is_left_alone():
    walmart = company_route.major_match("walmart")
    r = _req([_turn("company", walmart["cik"], walmart["name"])])
    assert chat.followup(r, "competitors of target") is None                    # names another company
    assert chat.followup(_req(), "what are their risks") is None               # nothing to lean on
    old = _turn("company", walmart["cik"], walmart["name"]); old["ts"] -= 5 * 3600
    assert chat.followup(_req([old]), "what are their risks") is None           # a stale subject


def test_asking_for_the_conversation_and_resetting():
    assert chat.followup(_req(), "show our conversation") == {"go": "/chat"}
    assert chat.followup(_req(), "what have we discussed") == {"go": "/chat"}
    assert chat.followup(_req(), "start over") == {"go": "/chat?clear=1"}


def test_chat_page_is_empty_until_asked_and_clears():
    r = client.get("/chat")
    assert r.status_code == 200 and "Nothing yet" in r.text
    r = client.get("/chat?clear=1", follow_redirects=False)
    assert r.status_code == 302


def test_company_page_remembers_the_turn_and_the_next_question_follows_it():
    walmart = company_route.major_match("walmart")
    c = TestClient(main.app, base_url="https://testserver")      # the cookie is Secure
    r = c.get(f"/s1/{walmart['cik']}?topic=competitors&q=who+are+the+competitors+to+walmart")
    assert r.status_code == 200 and chat.COOKIE in r.headers.get("set-cookie", "")
    r2 = c.get("/search?q=what+are+their+concerns+from+their+s1", follow_redirects=False)
    assert r2.status_code == 302 and r2.headers["location"].startswith(f"/s1/{walmart['cik']}?")
    assert "topic=risks" in r2.headers["location"]
    page = c.get(r2.headers["location"])
    assert "Continuing about" in page.text
    assert "competitors to walmart" in c.get("/chat").text.lower()
