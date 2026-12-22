"""Leaderboards (owner, 2026-12-22): never blanked, no rows hidden; every board page shows its data date, and the
notice until every row has been checked against the original source."""

import pathlib

from starlette.testclient import TestClient

from app import boards, db, main
from app.freshness import boards as gate

client = TestClient(main.app)
db.pool.open(wait=True)
ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_every_board_has_a_check_mapping():
    assert not [b.slug for b in boards.visible() if b.slug not in gate.SPECS]


def test_every_leaderboard_template_prints_the_notice_and_date():
    for name in ("board.html", "board_event_spending.html", "top_list.html"):
        assert "_board_notice.html" in (ROOT / "templates" / name).read_text(), name
    section = (ROOT / "templates" / "schools_section.html").read_text()
    assert "notice_text" in section and "as_of" in section


def test_a_board_page_keeps_its_rows_and_says_how_old_they_may_be():
    r = client.get("/boards/top-paid")
    assert r.status_code == 200 and gate.NOTICE in r.text and "Data as of" in r.text
    assert r.text.count('class="name-row"') >= 10 or "Page 1 of" in r.text      # nothing hidden


def test_an_unchecked_board_keeps_the_notice():
    assert gate.notice("census-pay-vs-income")["text"] == gate.NOTICE


def test_the_checking_job_reads_a_board():
    ok, why = gate.check_board(boards.BY_SLUG["top-paid"], top=3, dry_run=True)
    assert ok + sum(why.values()) >= 3
    ok, why = gate.check_top("org", dry_run=True)
    assert ok + sum(why.values()) > 0
    ok, why = gate.check_board(boards.BY_SLUG["census-pay-vs-income"], top=3, dry_run=True)    # a held board: reasons
    assert ok == 0 and why
