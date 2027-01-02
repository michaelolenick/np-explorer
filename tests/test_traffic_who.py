"""The morning report says who sent the traffic (owner, 2026-12-26)."""
import datetime as dt
from pathlib import Path

from app import report, traffic_report as tr, traffic_who as tw

NETS = "43.173.0.0\t43.173.255.255\t132203\tCN\tTENCENT-NET-AP-CN - Tencent Building, Kejizhongyi Avenue\n177.0.0.0\t177.255.255.255\t28573\tBR\tClaro NXT\n"
WIN = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{}.0.0.0 Safari/537.36"


def test_the_senders_are_named(monkeypatch, tmp_path):
    monkeypatch.setattr(tw, "ASN_FILE", tmp_path / "geo" / "n.tsv.gz")
    tw.save([NETS, "2a00::\t2a00::ffff\t1\tFR\tSIX\n"])
    monkeypatch.setattr(report, "NGINX", tmp_path)
    row = '{} - - [26/Dec/2026:03:00:00 -0600] "GET {} HTTP/2.0" {} 10 "-" "{}"\n'
    (tmp_path / "access.log").write_text(
        row.format("43.173.1.1", "/corporate/insider/a-1", 403, WIN.format(131)) * 3 + row.format("177.1.1.1", "/corporate/insider/a-1", 200, WIN.format(131))
        + row.format("177.1.1.2", "/person/b", 200, WIN.format(160)) + row.format("9.9.9.9", "/", 200, "ClaudeBot/1.0") + row.format("20.168.8.141", "/", 200, "curl"))
    who = tr.read_logs([dt.date(2026, 12, 26)])[dt.date(2026, 12, 26)]["who"]
    assert dict(who.groups) == {"Tencent Cloud scraper": 3, "Fake Windows Chrome from home addresses": 1}
    assert who.group_refused["Tencent Cloud scraper"] == 3 and sum(who.ips.values()) == 5
    text = who.text()
    assert "Tencent Building" in text and "AS132203" in text and "43.173.1.1" in text and "mostly /corporate/insider" in text and "9.9.9.9" not in text
    who.groups["Tencent Cloud scraper"], who.group_refused["Tencent Cloud scraper"] = 20_000, 5_000
    assert who.line() == "Who: Tencent Cloud scraper 20,000 (25% refused)."
    who.group_refused["Tencent Cloud scraper"] = 20_000                     # all refused: the email has it, the text does not (owner, 2027-01-02)
    assert "Tencent Cloud" not in who.line()


def test_no_network_list_still_reports(monkeypatch, tmp_path):
    monkeypatch.setattr(tw, "ASN_FILE", tmp_path / "missing.gz")
    who = tw.Who(tw.Networks.load())
    assert who.line() == "" and "none" in who.text()
    who.add("1.2.3.4", "GET /a HTTP/1.1", "200", "x")
    assert "unknown network" in who.text()


def test_the_weekly_list_job_needs_only_the_standard_library():
    import subprocess
    code = "import sys; sys.path.insert(0, '.'); sys.modules['dotenv'] = None; import scripts.update_dc_ranges"
    got = subprocess.run(["python3", "-I", "-c", code], capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent)
    assert got.returncode == 0, got.stderr
