"""The traffic report: classification from the log, the subject line, and jumps at the top."""
import datetime as dt

from app import report, traffic_report as tr


def test_log_classes(tmp_path, monkeypatch):
    line = '{ip} - - [22/Dec/2026:{h}:00:00 -0600] "GET {path} HTTP/2.0" 200 10 "-" "{ua}"\n'
    (tmp_path / "access.log").write_text("".join(line.format(ip=ip, h=h, path=p, ua=ua) for ip, h, p, ua in [
        ("1.2.3.4", "01", "/org/x", "Mozilla/5.0 (compatible; Googlebot/2.1)"),
        ("1.2.3.5", "01", "/org/x", "Mozilla/5.0 (compatible; GPTBot/1.0)"),
        ("1.2.3.6", "02", "/static/style.css", "Mozilla/5.0"),
        ("20.168.8.141", "02", "/", "curl"),
        ("1.2.3.7", "02", "/person/a", "Mozilla/5.0")]))
    monkeypatch.setattr(report, "NGINX", tmp_path)
    got = tr.read_logs([dt.date(2026, 12, 22)])[dt.date(2026, 12, 22)]
    assert dict(got["c"]) == {"requests": 5, "search": 1, "ai": 1, "static": 1, "ours": 1}
    assert got["hours"] == {"01": 2, "02": 3}


def _day(n, peak=10):
    return {"log": {k: n for k, _ in tr.LOG_ROWS}, "people": {k: n for k, _ in tr.PEOPLE_ROWS},
            "mcp": {k: 0 for k, _ in tr.MCP_ROWS}, "median_hour": 5, "peak_hour": peak, "p90_hour": 50_000,
            "crawlers": {}}


def _avg(n):
    return _day(n) | {"days": 7}


def test_jumps_come_first():
    quiet = tr.text_of(dt.date(2026, 12, 23), _day(1000), _day(1000), _avg(1000))
    assert quiet.startswith("No spikes or drops.") and "7-day avg" in quiet and "December 16" not in quiet
    loud = tr.text_of(dt.date(2026, 12, 23), _day(900_000, 200_000), _day(1000), _avg(1000))
    assert loud.startswith("SPIKE OR DROP:") and "Busiest hour 200,000" in loud


def test_only_twice_or_half_of_the_week_counts():
    """Owner, 2026-12-30: a text every morning, because a fixed week in December was the yardstick."""
    base = _avg(1000)
    base["log"]["requests"], base["people"]["visitors"] = 1_000_000, 600
    cur = _day(1000)
    cur["log"]["requests"], cur["people"]["visitors"] = 1_900_000, 310
    assert tr.jumps(cur, base, text=True) == []
    cur["log"]["requests"], cur["people"]["visitors"] = 2_000_000, 300
    assert tr.jumps(cur, base, text=True) == ["Requests 2,000,000, 2.0 times the 7-day average (1,000,000)", "People 300, down 50% from the 7-day average (600)"]
    cur = _day(1000)
    cur["log"]["requests"], cur["people"]["visitors"], cur["log"]["ai"] = 1_000_000, 600, 900_000
    assert tr.jumps(cur, base, text=True) == [] and tr.jumps(cur, base)[0].startswith("AI crawlers 900,000")      # a kind of bot: email only
    assert tr.jumps(cur, base | {"days": 0}) == []


def test_the_week_is_read_once_and_then_a_day_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "LOG_DAYS_FILE", tmp_path / "days.json")
    asked = []
    one = lambda: {"c": {"requests": 5}, "hours": {"01": 5}, "crawlers": {}}      # noqa: E731
    monkeypatch.setattr(tr, "read_logs", lambda days: asked.append(len(days)) or {d: one() for d in days})
    day = dt.date(2026, 12, 20)
    assert len(tr.week_logs(day, {day: one()})) == 7 and asked == [7]
    week = tr.week_logs(day + dt.timedelta(days=1), {})
    assert asked == [7] and max(week) == day and min(week) == day - dt.timedelta(days=6)


def test_the_hourly_alert_follows_the_past_week():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("bot_watch", Path(__file__).resolve().parent.parent / "scripts/bot_watch.py")
    bw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bw)
    hour = dt.datetime(2026, 12, 30, 6)
    key = lambda h: (hour - dt.timedelta(hours=h)).strftime("%d/%b/%Y:%H")      # noqa: E731
    by = {key(h): 100 for h in range(1, 169)} | {key(200): 99_999, key(0): 5000}
    assert bw.usual(by, hour) == (100.0, 168)                                  # neither the hour itself nor anything older

