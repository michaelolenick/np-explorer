"""Front page to Ella's design (owner, 2026-12-22): every link resolves to a route, numbers come from counts, the menu."""

import pathlib
import re

from starlette.testclient import TestClient

from app import db, homecounts, main

db.pool.open(wait=True)
client = TestClient(main.app)
ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_every_front_page_link_resolves():
    links = sorted(set(re.findall(r'link\("[^"]*", "([^"]+)"', (ROOT / "templates" / "index.html").read_text())))
    assert len(links) > 60
    bad = [(u, r) for u in links if (r := client.get(u).status_code) != 200]
    assert not bad, bad


def test_front_page_layout_and_menu():
    homecounts.refresh()
    html = client.get("/?more=1").text
    for want in ('class="cl-grid"', 'id="browse"', 'id="hx-filter"', "public-record sources", 'class="ideas-signup',
                 ">Browse</a>", ">Leaderboards</a>", ">Deep queries</a>", ">Support FURP</a>"):
        assert want in html, want
    assert "2,494,073,899" not in html                       # the mock's figure is never typed in


def test_counts_never_look_negative():
    # owner, 2026-12-22: "~5.7M" read as -5.7M in Courier. No tilde or minus sign in front of a count.
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "templates" / "index.html").read_text()
    assert not re.search(r"""["\x27>]\s*[~\u2212-]\s*(\{|\d)""", src)
