"""Nightly payroll update: years are checked one by one, and a Socrata source's version is its rowsUpdatedAt."""
from loader import gov_payroll as g


class R:
    def raise_for_status(self):
        pass

    def json(self):
        return {"rowsUpdatedAt": 1798000000}


def test_parts_of_a_multi_year_source():
    parts = g.parts_of(g.BY_KEY["gov_boston"])
    assert len(parts) == len(g.BOSTON_YEARS) and all(len(one.fetch[1]) == 1 and part == one.fetch[1][0][1] for part, one in parts)
    assert g.parts_of(g.BY_KEY["gov_fl"])[0][0] == ""


def test_socrata_version(monkeypatch):
    asked = []
    monkeypatch.setattr(g.fetch, "get", lambda url, **kw: asked.append(url) or R())
    assert g.version_at_source(g.BY_KEY["gov_il"], "") == ("rows:1798000000", 1798000000)
    part, one = g.parts_of(g.BY_KEY["gov_mo"])[0]
    assert g.version_at_source(g.BY_KEY["gov_mo"], part)[0] == "rows:1798000000"
    assert asked[0].endswith("2ke2-x724.json") and "data.mo.gov/api/views/" in asked[1]


def test_nevada_is_one_file():
    assert g.BY_KEY["gov_nv"].fetch[0] == "get" and len(g.parts_of(g.BY_KEY["gov_nv"])) == 1


def test_a_form_post_names_its_content_type(monkeypatch):
    from types import SimpleNamespace

    from loader import gov_payroll as gp
    sent = {}
    monkeypatch.setattr(gp.fetch, "post", lambda url, **kw: sent.update(kw) or SimpleNamespace(raise_for_status=lambda: None, content=b"{}"))
    assert gp._api("https://p.gov/all", data=b"start=0") == b"{}"
    assert sent["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
