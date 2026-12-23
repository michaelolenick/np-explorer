"""Owner, 2026-12-22, no exceptions: nothing public goes out without a check of the original source for a newer filing.
These tests fail the build when something can. Do not weaken them or add an exemption without the owner saying so."""
import ast
import datetime as dt
import importlib
import re
from pathlib import Path

import pytest

from app import freshness, ideas, insights, linkedin, reporters

ROOT = Path(__file__).resolve().parent.parent

# Every function that sends mail or posts. "gated": its figures come through the freshness gate. Anything else says why
# it carries no published figures. A new sender fails test_every_sender_is_listed until it is decided here.
SENDERS = {
    "app/reporters.py::_postmark": "transport; its two content callers are tested below",
    "app/reporters.py::send_welcome": "gated",
    "app/reporters.py::send_daily": "gated",
    "app/mailer.py::send": "transport",
    "app/mailer.py::notify_owner": "owner alert, internal",
    "app/mailer.py::send_digest": "owner digest of site messages, internal",
    "app/report.py::send": "the owner's own site report, internal",
    "app/accounts.py": "sign-in link, no figures",
    "app/space.py": "access request to staff, no figures",
    "app/support.py": "donation receipt to the donor, no published figures",
    "app/contact.py": "forwards a visitor's message to staff",
    "app/alliance.py::submit": "forwards an Alliance application to the owner (owner, 2026-12-22); no published figures",
    "app/openrouter_gate.py": "owner approval alert, internal",
    "scripts/health.py": "owner alert, internal",
    "scripts/queue_email.py": "owner alert, internal",
    "scripts/board_watch.py": "owner alert, internal",
    "scripts/worker_watch.py": "owner alert, internal",
    "scripts/waitroom.py": "owner alert, internal",
    "scripts/blocked_email.py": "owner alert, internal",
    "scripts/hv_rollup.py": "owner traffic summary, internal",
}
SEND = re.compile(r"api\.postmarkapp\.com/email|mailer\.send\(|\b_postmark\(")


def _sources():
    for d in ("app", "scripts", "loader"):
        yield from sorted((ROOT / d).rglob("*.py"))


def test_every_sender_is_listed():
    unlisted = []
    for path in _sources():
        text = path.read_text()
        rel = path.relative_to(ROOT).as_posix()
        if not SEND.search(text) or rel in SENDERS:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and SEND.search(ast.get_source_segment(text, node) or ""):
                if f"{rel}::{node.name}" not in SENDERS:
                    unlisted.append(f"{rel}::{node.name}")
    assert not unlisted, f"new way to send mail; put it through the freshness gate: {unlisted}"


def test_linkedin_has_one_door():
    for path in _sources():
        text = path.read_text()
        if "rest/posts" not in text and "POSTS_URL" not in text:
            continue
        assert path.name == "linkedin.py", f"{path} posts to LinkedIn outside app/linkedin.py"
        uses = [n.name for n in ast.walk(ast.parse(text)) if isinstance(n, ast.FunctionDef)
                and re.search(r"\bPOSTS_URL\b", ast.get_source_segment(text, n) or "")]
        assert set(uses) <= {"_publish_post", "_comment"}, uses


def test_every_insight_names_a_source_and_a_check():
    bad = []
    for i in insights.load_all():
        if i.get("held"):                                 # declared unverifiable: it must never publish
            r = insights.run_one(i, store=False)
            assert not r["ok"] and r["held"] and not r["rows"], i["slug"]
            continue
        checks = i.get("fresh") or []
        if not i.get("source") or not checks or not re.search(r"\bfiled\b", i["sql"]):
            bad.append(i["slug"])
            continue
        for family, _ in checks:
            assert hasattr(importlib.import_module(f"app.freshness.{family}"), "check"), (i["slug"], family)
    assert not bad, f"insights that could publish unchecked: {bad}"


ROW = {"crd": "1", "filed": dt.date(2026, 1, 1)}


def test_no_check_or_a_failing_check_holds():
    assert not freshness.gate([ROW], source="Form ADV", checks=[]).rows
    assert not freshness.gate([ROW], source="Form ADV", checks=[("no_such_family", {})]).rows


def test_a_figure_without_a_date_is_held(monkeypatch):
    from app.freshness import adv
    monkeypatch.setattr(adv, "check", lambda rows, cols: [None] * len(rows))
    assert not freshness.gate([{"crd": "1"}], source="Form ADV", checks=[("adv", {})]).rows
    got = freshness.gate([ROW], source="Form ADV", checks=[("adv", {})])
    assert got.rows[0]["cite"] == "Form ADV, filed January 1, 2026"


def test_newer_filing_holds(monkeypatch):
    from app.freshness import adv
    monkeypatch.setattr(adv, "_latest", lambda crd, funds: (dt.date(2026, 6, 11), None))
    assert "newer Form ADV" in adv.check([ROW], {"crd": "crd"})[0]


@pytest.fixture
def nothing_cleared(monkeypatch):
    monkeypatch.setattr(insights, "cleared_hooks", lambda slugs: {})
    monkeypatch.setattr(insights, "verify", lambda slugs, status=None: {})
    monkeypatch.setattr(freshness, "record_hold", lambda *a, **k: None)


def test_nothing_uncleared_reaches_email(nothing_cleared, monkeypatch):
    from app import db
    db.pool.open(wait=True)
    sent = []
    monkeypatch.setattr(reporters, "_postmark", lambda *a: sent.append(a) or (200, []))
    assert reporters.send_daily(dt.date(2026, 12, 22), status=lambda m: None) == 0
    assert not sent
    assert reporters.welcome_finds(0) == []


def test_nothing_uncleared_reaches_linkedin(nothing_cleared, monkeypatch):
    calls = []
    monkeypatch.setattr(linkedin, "_api_post", lambda *a: calls.append(a))
    with pytest.raises(linkedin.NotCleared):
        linkedin._publish_post("t", "p", "text", [{"slug": "x", "cite": "c", "question": "q", "line": "l"}])
    with pytest.raises(linkedin.NotCleared):
        linkedin._publish_post("t", "p", "text", [])
    assert not calls


def test_site_shows_a_notice_not_the_figure(nothing_cleared):
    from app import db
    db.pool.open(wait=True)
    with db.conn() as conn:
        r = conn.execute("SELECT id FROM home_ideas WHERE intent->>'intent' = 'insight' LIMIT 1").fetchone()
    if not r:
        pytest.skip("no finds stored")
    assert ideas.fetch([r["id"]])[0]["question"].startswith("Held until")
    assert ideas.fetch([r["id"]], publish=True) == []
