"""Every sign-up is kept from the moment it is submitted, and the pages that point machines to the connector."""
from fastapi.testclient import TestClient

from app import main, signups

client = TestClient(main.app, base_url="https://testserver")


def test_export_is_private_and_safe():
    assert client.get("/admin/signups", follow_redirects=False).status_code == 303
    assert client.get("/admin/signups.csv", follow_redirects=False).status_code == 303
    import datetime as dt
    out = signups.as_csv([{"email": "a@b.co", "name": "=HYPERLINK(1)", "auth_method": "password", "status": "unverified",
                           "created_at": dt.datetime(2026, 12, 23), "newsletter": False, "alliance": True, "applied": False}])
    assert "'=HYPERLINK(1)" in out and "a@b.co" in out and ",no,no,yes" in out


def test_bots_are_pointed_to_the_connector():
    page = client.get("/for-ai").text
    assert "FURP FOR BOTS AND AI ASSISTANTS" in page and "https://mcp.furp.org" in page and "/oauth/join" in page
    home = client.get("/").text
    assert "Are you a bot or an AI assistant?" in home and 'href="/for-ai"' in home
    assert "/for-ai" in client.get("/llms.txt").text and "mcp.furp.org" in client.get("/llms.txt").text
    assert "/for-ai" in open("static/robots.txt").read()


def test_the_list_renders_for_the_owner(monkeypatch):
    import datetime as dt
    monkeypatch.setattr(signups, "_super", lambda request: {"id": 1, "email": "o@example.org", "name": "O"})
    monkeypatch.setattr(signups, "_rows", lambda: [{"id": 1, "email": "new@example.org", "name": None, "auth_method": "google", "status": "active",
                                                    "created_at": dt.datetime(2026, 12, 23), "last_login": None, "newsletter": True,
                                                    "daily_blast": False, "alliance": False, "applied": True}])
    r = client.get("/admin/signups")
    assert r.status_code == 200 and "new@example.org" in r.text and "google" in r.text
    assert "new@example.org" in client.get("/admin/signups.csv").text
