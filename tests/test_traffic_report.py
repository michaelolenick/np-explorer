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


def test_jumps_come_first():
    quiet = tr.text_of(dt.date(2026, 12, 23), _day(1000), _day(1000), _day(1000))
    assert quiet.startswith("No sudden jumps.")
    loud = tr.text_of(dt.date(2026, 12, 23), _day(900_000, 200_000), _day(1000), _day(1000))
    assert loud.startswith("SUDDEN JUMP:") and "Busiest hour: 200,000" in loud
