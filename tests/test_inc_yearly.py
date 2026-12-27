"""The yearly sources: each update only looks for something newer."""
from loader import cohort_default as cd, geo, k12


def test_newest_cohort_file():
    page = 'x 2025-09/EligibleSchoolFileFY2022Official.xlsx y 2026-09/EligibleSchoolFileFY2023OfficialFinal.xlsx'
    assert cd.newest_file(page) == (2023, "https://fsapartners.ed.gov/sites/default/files/2026-09/EligibleSchoolFileFY2023OfficialFinal.xlsx")
    assert cd.newest_file("nothing") is None


def test_k12_newer_year(monkeypatch):
    monkeypatch.setattr(k12, "get", lambda url: {"results": [1] if "/2024/" in url else []})
    assert k12.newer_year("directory", 2023, 2026) == 2024
    assert k12.newer_year("directory", 2024, 2026) is None
    cols, rows = k12.table_of([{"LEAID": 100005, "Lea Name": "A", "x": None}])
    assert cols == {"leaid": "text", "lea_name": "text", "x": "text"} and rows == [["0100005", "A", None]]


def test_geo_version():
    assert geo.version_of(2027, lambda url: {}) is None
    assert geo.version_of(2026, lambda url: {"last-modified": "m"}) == "2026|m|m|m"
    assert any("TIGER2026/ZCTA520" in u for u in geo.urls(2026).values())
