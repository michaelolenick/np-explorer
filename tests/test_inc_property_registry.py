"""Nightly property update: portal pages stop at the last page, and only the staged version marks count."""
from loader import property_pwc, property_registry as reg


class R:
    def __init__(self, rows):
        self.rows, self.content = rows, b"[]"

    def raise_for_status(self):
        pass

    def json(self):
        return self.rows


def test_pages_filter_and_stop(monkeypatch):
    asked = []

    def get(url, params=None, **kw):
        asked.append(params)
        return R([{"entityid": "1"}])
    monkeypatch.setattr(reg.polite, "get", get)
    monkeypatch.setattr(reg.polite, "archive_bytes", lambda *a, **k: None)
    got = list(reg.pages("CO", ":updated_at > '2026-12-09T00:00:00'"))
    assert got == [[{"entityid": "1"}]] and len(asked) == 1 and asked[0]["$where"].startswith(":updated_at")


def test_parcel_rows_skip_no_gpin():
    feats = [{"attributes": {"objectid": 1, "GPIN": None}}, {"attributes": {"objectid": 2, "GPIN": " 7 ", "CAMA_OWNER_CUR": "A & B LLC"}}]
    rows = list(property_pwc.parcel_rows(feats))
    assert len(rows) == 1 and rows[0][3] == "7" and rows[0][5] == "A AND B LLC"
