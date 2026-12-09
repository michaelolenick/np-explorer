"""Owner rule (2026-12-09): nothing on the FURP servers or the owner's Mac may connect to a court or clerk site. Docket fetching
happens only on the Windows VM; FURP only loads files the VM drops in /data/dockets/incoming/. This test fails the deploy if
the docket loader gains any network code, or any code under the repo names a court/clerk site."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NET = re.compile(r"^\s*(import|from)\s+(httpx|requests|urllib|urllib3|socket|aiohttp|http\.client|ftplib|smtplib|paramiko|selenium|playwright)\b", re.M)
COURT = re.compile(r"mypalmbeachclerk|ecaseview|pacer\.(uscourts|gov)|courtlistener|odysseyportal|tylertech|\bclerk\w*\.(com|org|gov|us)\b|"
                   r"\bcourts?\.[a-z]{2}\.gov|uscourts\.gov|judici\.com|ecourts?\.", re.I)


def test_docket_loader_has_no_network_code():
    src = (ROOT / "loader" / "dockets.py").read_text()
    assert not NET.search(src), "loader/dockets.py must never make network calls: docket fetching is only on the Windows VM"
    assert "http://" not in src and "https://" not in src


def test_no_code_names_a_court_site():
    bad = []
    for sub in ("app", "loader", "scripts", "templates", "deploy"):
        for p in (ROOT / sub).rglob("*"):
            if p.is_file() and p.suffix in (".py", ".sh", ".html", ".conf", ".yml", ".txt", "") and "dockets" not in p.name:
                try:
                    for i, line in enumerate(p.read_text(errors="ignore").splitlines(), 1):
                        if COURT.search(line):
                            bad.append(f"{p.relative_to(ROOT)}:{i}")
                except OSError:
                    pass
    assert not bad, "court/clerk site named in code (owner rule: fetch only on the Windows VM): " + ", ".join(bad[:10])
