"""The daily text leads with what is urgent."""
import datetime as dt
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("daily_text", Path(__file__).resolve().parent.parent / "scripts" / "daily_text.py")
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)


def test_urgent_comes_first():
    items = d.urgent(3, 10, 2.0, ["1 STUCK: signups"], 0)
    assert items[0].startswith("search failing") and "OpenRouter key has $2.00 left" in items
    assert d.message(dt.date(2026, 12, 23), items, "usage").startswith("URGENT: search failing")
    assert d.message(dt.date(2026, 12, 23), d.urgent(0, 10, 20.0, [], 0), "usage").startswith("Nothing urgent.")


def test_stuck_is_said_in_plain_words():
    body = ("1 STUCK\n\n- STUCK, failing 4 nights in a row since 2026-12-19: Nightly loads: other errors: sam failed (exit 1): ; "
            "Traceback; uk companies failed (exit 1)  [data]\n  Repair: none\n\nChecked: 126 items")
    out = d.plain_stuck(body, {"uk companies": ["fixed today", "2026-12-23"]}, dt.date(2026, 12, 23))
    assert "UK companies data not updating 4 nights, fixed today" in out
    assert any(x.startswith("federal contractor registry (SAM)") and "nobody is fixing it" in x for x in out)
    later = d.plain_stuck(body, {"uk companies": ["fixed", "2026-12-23"]}, dt.date(2026, 12, 26))
    assert any("still failing after the fix" in x for x in later)


def test_the_words_the_site_check_writes_are_the_words_looked_for():
    """2026-12-23: the text looked for "checks" while the site check writes "Checked:", so every stuck item was missed."""
    from pathlib import Path
    assert '"Checked: ' in Path("scripts/health.py").read_text() or "Checked: {" in Path("scripts/health.py").read_text()
    assert "LIKE '%Checked: %'" in Path("scripts/daily_text.py").read_text()
