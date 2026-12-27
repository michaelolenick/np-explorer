"""USPTO's daily and weekly files load every night (owner, 2026-12-27): the updater sat on an unmerged branch for two months."""
import datetime as dt
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GRANT = b"""<?xml version="1.0"?><us-patent-grant><us-bibliographic-data-grant>
<publication-reference><document-id><country>US</country><doc-number>12345678</doc-number><kind>B2</kind><date>20261222</date></document-id></publication-reference>
<application-reference appl-type="utility"><document-id><doc-number>18000001</doc-number><date>20240105</date></document-id></application-reference>
<invention-title>Paper cup holder</invention-title><number-of-claims>7</number-of-claims>
<us-parties><inventors><inventor><addressbook><last-name>Doe</last-name><first-name>Pat</first-name><address><city>Austin</city><state>TX</state><country>US</country></address></addressbook></inventor></inventors></us-parties>
<assignees><assignee><addressbook><orgname>Cup Works Inc.</orgname><role>02</role><address><city>Austin</city><state>TX</state><country>US</country></address></addressbook></assignee></assignees>
</us-bibliographic-data-grant><abstract><p>A holder for paper cups.</p></abstract></us-patent-grant>"""


def test_a_grant_keeps_the_title_the_abstract_and_the_people():
    from loader import patents_xml
    pat, assignees, inventors, _ = patents_xml.grant(GRANT, "ipgb20261222.xml", dt.date(2026, 12, 22))
    assert pat[0] == "12345678" and pat[3] == dt.date(2026, 12, 22) and pat[4:7] == ("Paper cup holder", "A holder for paper cups.", 7)
    assert inventors[0][3:5] == ("Pat", "Doe") and assignees[0][3] == "Cup Works Inc."


def test_it_runs_every_night():
    sh = (ROOT / "scripts/nightly.sh").read_text()
    assert [ln for ln in sh.splitlines() if ln.startswith('src "uspto daily" ')]


def test_a_failure_is_loud_and_a_deferred_file_is_not(monkeypatch):
    from loader import ip_firms, patents_xml, trademarks_xml, uspto
    ran = []
    monkeypatch.setattr(uspto, "ensure_dirs", lambda: None)
    monkeypatch.setattr(uspto.db, "only_one", lambda name: object())
    monkeypatch.setattr(uspto, "status_line", lambda *a, **k: ran.append("done"))
    monkeypatch.setattr(uspto, "boards", lambda status=None: ran.append("boards"))
    monkeypatch.setattr(ip_firms, "derive", lambda *a, **k: ran.append("firms"))
    monkeypatch.setattr(patents_xml, "refresh", lambda status=None: {"grants": {"files": 1}})

    def raises(e):
        def f(status=None):
            raise e
        return f
    monkeypatch.setattr(trademarks_xml, "refresh", raises(uspto.Deferred("x")))
    uspto.daily(status=lambda m: None)
    assert ran == ["firms", "boards", "done"]
    monkeypatch.setattr(trademarks_xml, "refresh", raises(ValueError("bad file")))
    with pytest.raises(SystemExit):
        uspto.daily(status=lambda m: None)
