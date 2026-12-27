"""Regulations.gov loader: commenter extraction keeps organizations and drops private individuals (no network)."""
from loader import regs


def test_commenter_keeps_organizations_only():
    assert regs.commenter("Comment submitted by Kansas Department of Health and Environment (KDHE)") == "Kansas Department of Health and Environment"
    assert regs.commenter("Comment submitted by ONE Future Coalition") == "ONE Future Coalition"
    assert regs.commenter("Comment from Acme Energy, LLC") == "Acme Energy, LLC"
    assert regs.commenter("Comment submitted by Joe Huber") is None
    assert regs.commenter("Comment submitted by Anonymous Anonymous") is None
    assert regs.commenter("Public Submission") is None and regs.commenter(None) is None
    assert regs.norm("Acme Energy, LLC") == "acme energy llc"


def test_nightly_is_harmless_without_a_key(monkeypatch, capsys):
    monkeypatch.setattr(regs, "KEY", "")
    assert regs.need_key() is True
    assert "api.data.gov" in capsys.readouterr().out


def test_the_docket_is_in_the_comment_id():
    assert regs.docket_of("EPA-HQ-OAR-2021-0317-0042") == "EPA-HQ-OAR-2021-0317"
    assert regs.docket_of("EPA-HQ-OAR-2021-0317-DRAFT-0042") == "EPA-HQ-OAR-2021-0317"


def test_paging_goes_on_from_the_last_date_in_eastern_time(monkeypatch):
    """Records are dated in UTC and the filter takes Eastern time; read as UTC it skipped five hours of comments at every restart."""
    import datetime as dt
    asked = []

    def api(path, p):
        asked.append(p)
        n = len(asked)
        return {"data": [{"id": str(n), "attributes": {"lastModifiedDate": f"2026-07-01T12:00:{n:02d}Z"}}], "meta": {"hasNextPage": n < 22}}
    monkeypatch.setattr(regs, "api", api)
    got = list(regs.pages("comments", {}, dt.datetime(2026, 1, 1, 12, tzinfo=dt.timezone.utc)))
    assert len(got) == 22 and got[-1][1].second == 22
    assert asked[0]["filter[lastModifiedDate][ge]"] == "2026-01-01 07:00:00"          # winter
    assert asked[20]["filter[lastModifiedDate][ge]"] == "2026-07-01 08:00:20" and asked[20]["page[number]"] == 1


def test_a_stuck_second_is_stepped_over(monkeypatch):
    import datetime as dt
    asked = []

    def api(path, p):
        asked.append(p)
        return {"data": [{"id": "1", "attributes": {"lastModifiedDate": "2026-07-01T12:00:00Z"}}], "meta": {"hasNextPage": len(asked) < 41}}
    monkeypatch.setattr(regs, "api", api)
    list(regs.pages("comments", {}, None))
    assert asked[40]["filter[lastModifiedDate][ge]"] == "2026-07-01 08:00:01"


def test_the_history_goes_backward(monkeypatch):
    import datetime as dt
    asked = []

    def api(path, p):
        asked.append(p)
        n = len(asked)
        return {"data": [{"id": str(n), "attributes": {"lastModifiedDate": f"2026-07-01T12:00:{40 - n:02d}Z"}}], "meta": {"hasNextPage": n < 22}}
    monkeypatch.setattr(regs, "api", api)
    got = list(regs.pages("comments", {}, dt.datetime(2026, 8, 1, 12, tzinfo=dt.timezone.utc), newest_first=True))
    assert asked[0]["filter[lastModifiedDate][le]"] == "2026-08-01 08:00:00" and asked[0]["sort"] == "-lastModifiedDate"
    assert asked[20]["filter[lastModifiedDate][le]"] == "2026-07-01 08:00:20" and got[-1][1].second == 18


def test_pages():
    import pytest
    from fastapi.testclient import TestClient

    from app import db
    from app.main import app
    try:
        db.pool.open(wait=True)
    except Exception:
        pytest.skip("no database")
    with db.conn() as conn:
        if conn.execute("SELECT to_regclass('regs.dockets') AS t").fetchone()["t"] is None:
            pytest.skip("not loaded")
        d = conn.execute("SELECT id FROM regs.dockets ORDER BY id LIMIT 1").fetchone()
        o = conn.execute("SELECT norm, docket_id FROM regs.comments WHERE norm IS NOT NULL AND withdrawn IS NOT TRUE LIMIT 1").fetchone()
    c = TestClient(app)
    r = c.get("/regulations")
    assert r.status_code == 200 and "Environmental Protection Agency" in r.text
    assert c.get("/regulations", params={"q": "ozone 100%", "agency": "EPA"}).status_code == 200
    assert f"/regulations/docket/{d['id']}" in c.get("/regulations", params={"q": d["id"]}).text
    assert c.get(f"/regulations/docket/{d['id']}").status_code == 200
    assert c.get("/regulations/docket/none").status_code == 404 and c.get("/regulations/commenter/no such name").status_code == 404
    if o:
        assert f"/regulations/docket/{o['docket_id']}" in c.get("/regulations/commenter/" + o["norm"]).text


def test_the_nrcs_titles_and_surnames():
    assert regs.commenter("Comment on FR Doc # 2026-20335, NRC-2025-1568-0002, from State of New York / NYSERDA") == "State of New York / NYSERDA"
    assert regs.commenter("Comment (7) on FR Doc # 2026-20335, from NO THREE MILE ISLAND RESTART, INC.") == "NO THREE MILE ISLAND RESTART, INC"
    assert regs.commenter("Comment on FR Doc # 2026-20335") is None and regs.commenter("Comment on FR Doc # 2026-20335, from Jane Doe") is None
    assert regs.commenter("Comment from Power, John") is None and regs.commenter("Comment from Acme, Inc.") == "Acme, Inc"
