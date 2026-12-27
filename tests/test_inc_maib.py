"""Nightly MAIB update: only new or changed GOV.UK pages are taken, and CSV dates are read from the file."""
import datetime as dt

from loader import maib, maib_reports


def test_changed_docs():
    held = {"/a": dt.datetime(2026, 12, 3, tzinfo=dt.timezone.utc), "/b": dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)}
    page = {"total": 3, "results": [{"link": "/c", "public_timestamp": "2026-12-10T00:00:00Z"},
                                    {"link": "/a", "public_timestamp": "2026-12-03T00:00:00Z"},
                                    {"link": "/b", "public_timestamp": "2026-12-09T00:00:00Z"}]}
    asked = []

    def get(url):
        asked.append(url)
        return page
    assert [r["link"] for r in maib_reports.changed_docs(held, get=get)] == ["/c", "/b"]
    assert len(asked) == 1 and "order=-public_timestamp" in asked[0]


def test_data_date(tmp_path):
    p = tmp_path / "occurrences.csv"
    p.write_text('Occurrence_Id;Last_Updated_At\n"a";"2026-06-29"\n"b";"2026-05-01"\n', encoding="utf-8")
    assert maib.data_date(p) == dt.date(2026, 6, 29)
