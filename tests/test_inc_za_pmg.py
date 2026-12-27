"""Nightly PMG update: pages are read only back to the window, and only newer register editions are taken."""
import datetime as dt

from loader import za_pmg, za_register


class Conn:
    def __init__(self):
        self.written = []

    def execute(self, sql, args=()):
        class R:
            rowcount = 1

            def fetchall(self_):
                return []
        if sql.lstrip().startswith("INSERT"):
            self.written.append(args[0])
        return R()

    def commit(self):
        pass


def test_recent_meetings_stops_at_the_floor(monkeypatch):
    pages = [{"next": "x", "results": [{"id": 3, "date": "2026-12-17T10:00:00+00:00", "attendance_url": "u3"}]},
             {"next": "x", "results": [{"id": 2, "date": "2026-01-01T10:00:00+00:00"}]},
             {"next": "x", "results": [{"id": 1, "date": "2025-01-01T10:00:00+00:00"}]}]
    asked = []

    def page(path, **params):
        asked.append(params["page"])
        return pages[params["page"]]
    monkeypatch.setattr(za_pmg, "_page", page)
    c = Conn()
    n, todo = za_pmg.recent_meetings(c, dt.date(2026, 10, 1))
    assert asked == [0, 1] and n == 1 and todo == [(3, "u3")] and c.written == [3]


def test_new_register_editions():
    html = ('<a href="https://static.pmg.org.za/Register_of_members_interests_june_2026.pdf">a</a>'
            '<a href="https://static.pmg.org.za/Register_of_members_interests_july_2027.pdf">b</a>'
            '<a href="https://static.pmg.org.za/Register_of_Members_Interests_2019.pdf">c</a>')
    got = za_register.new_editions(html, {"2023", "2024", "2025", "2026"})
    assert list(got) == ["2027"] and got["2027"][0] == "July 2027"
