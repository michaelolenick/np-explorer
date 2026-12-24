"""Figures carry their source and date, and nothing is held back (the owner removed the hold rule on 2026-12-24)."""
import ast
import datetime as dt
import re
from pathlib import Path

from app import freshness, insights

ROOT = Path(__file__).resolve().parent.parent


def test_nothing_is_held_and_dated_rows_say_so():
    rows = [{"n": 1, "filed": dt.date(2026, 6, 11)}, {"n": 2, "filed": None}, {"n": 3, "filed": dt.date(2020, 1, 1), "source": "Form D"}]
    got = freshness.gate(rows, source="Form ADV", checks=[("no_such_family", {})])
    assert [r["cite"] for r in got.rows] == ["Form ADV, filed June 11, 2026", "Form ADV", "Form D, filed January 1, 2020"]
    assert not got.held and freshness.check(rows, []) == [None] * 3


def test_every_insight_names_a_source():
    assert not [i["slug"] for i in insights.load_all() if not i.get("source")]


def test_a_failed_insight_has_no_page_text(monkeypatch):
    monkeypatch.setattr(insights, "query", lambda ins: 1 / 0)
    r = insights.run_one(insights.load_all()[0], store=False)
    assert not r["ok"] and r["error"].startswith("ZeroDivisionError")


def test_linkedin_has_one_door():
    for d in ("app", "scripts", "loader"):
        for path in sorted((ROOT / d).rglob("*.py")):
            text = path.read_text()
            if "rest/posts" not in text and "POSTS_URL" not in text:
                continue
            assert path.name == "linkedin.py", f"{path} posts to LinkedIn outside app/linkedin.py"
            uses = [n.name for n in ast.walk(ast.parse(text)) if isinstance(n, ast.FunctionDef)
                    and re.search(r"\bPOSTS_URL\b", ast.get_source_segment(text, n) or "")]
            assert set(uses) <= {"_publish_post", "_comment"}, uses
