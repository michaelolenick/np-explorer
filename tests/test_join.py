import re

from fastapi.testclient import TestClient

from app import alliance, config, contact, main

c = TestClient(main.app)
GOOD = {"name": "Ada Example", "email": "ada@gmail.com", "location": "Leeds", "organization": "",
        "how": "Checking filings.", "why": "Sunshine.", "website": ""}


def _token():
    return contact.issue_token(now=__import__("time").time() - 30)


def test_form_has_every_field_and_the_honeypot():
    t = c.get("/join").text
    for name in ("name", "email", "location", "organization", "how", "why", "website"):
        assert f'name="{name}"' in t, name
    assert "captcha" not in t.lower()


def test_submit_stores_and_thanks_and_bots_are_dropped(monkeypatch):
    got = []
    monkeypatch.setattr(alliance, "submit", lambda form: got.append(form) or True)
    r = c.post("/join", data={**GOOD, "t": _token()})
    assert "Thanks - Michael will be in touch." in r.text and got[0]["email"] == "ada@gmail.com"
    c.post("/join", data={**GOOD, "website": "http://spam.example", "t": _token()})
    assert len(got) == 1
    assert c.post("/join", data={**GOOD, "why": "", "t": _token()}).status_code == 400


def test_email_goes_to_the_owner_with_the_applicant_as_reply_to():
    m = alliance.message(alliance.validate(GOOD)[0])
    assert m["To"] == config.REPORT_TO and m["ReplyTo"] == "ada@gmail.com" and "Sunshine." in m["TextBody"]


def test_team_page_and_footer_links():
    t = c.get("/team").text
    for who in ("Michael Olenick, founder (Bloomington, Indiana)", "Mike Leidig, news and media (Vienna, Austria)",
                "Artur Nunes, development (Brazil)", "Ella Norton, design and mission (South Africa / Thailand)",
                "Kevin Koym, Tech Ranch (Austin, Texas)", "Kelly Carnahan and Jim Stowers, Write Design Group"):
        assert who in re.sub(r"\s+", " ", t), who
    assert 'href="/join"' in t
    for path in ("/", "/about"):
        assert '<a href="/join">Join the Alliance</a>' in c.get(path).text.split("<footer")[1], path
