"""The daily text leads with what is urgent."""
import datetime as dt
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("daily_text", Path(__file__).resolve().parent.parent / "scripts" / "daily_text.py")
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)


def test_urgent_comes_first():
    items = d.urgent(3, 10, 2.0, ["1 STUCK: signups"], [])
    assert items[0].startswith("search failing") and "OpenRouter key has $2.00 left" in items
    assert d.message(dt.date(2026, 12, 23), items, "usage").startswith("URGENT: search failing")
    assert d.message(dt.date(2026, 12, 23), d.urgent(0, 10, 20.0, [], []), "usage").startswith("Nothing urgent.")


def test_stuck_is_said_in_plain_words():
    body = ("1 STUCK\n\n- STUCK, failing 4 nights in a row since 2026-12-19: Nightly loads: other errors: sam failed (exit 1): ; "
            "Traceback; uk companies failed (exit 1)  [data]\n  Repair: none\n\nChecked: 126 items")
    out = d.plain_stuck(body, {"uk companies": ["fixed today", "2026-12-23"]}, dt.date(2026, 12, 23))
    assert "UK companies stalled 4 nights, fixed today" in out
    assert any(x.startswith("federal contractor registry (SAM)") and "nobody is fixing it" in x for x in out)
    later = d.plain_stuck(body, {"uk companies": ["fixed", "2026-12-23"]}, dt.date(2026, 12, 26))
    assert any("still failing after the fix" in x for x in later)


def test_the_words_the_site_check_writes_are_the_words_looked_for():
    """2026-12-23: the text looked for "checks" while the site check writes "Checked:", so every stuck item was missed."""
    from pathlib import Path
    assert '"Checked: ' in Path("scripts/health.py").read_text() or "Checked: {" in Path("scripts/health.py").read_text()
    assert "LIKE '%Checked: %'" in Path("scripts/daily_text.py").read_text()


def test_a_stalled_loader_is_named_with_its_nights():
    """2026-12-24: an upload error cut off mid-word read "puc_ data not updating 5 nights" while that data was a night old."""
    line = "- STUCK, failing {} nights in a row since 2026-12-19: {}  [data]\n  Repair: none"
    say = lambda n, rest: d.plain_stuck("1 STUCK\n\n" + line.format(n, rest), {}, dt.date(2026, 12, 24))      # noqa: E731
    assert say(3, "Nightly load: State utility commission dockets: puc failed (exit 1): TX error: HTTP 500")[0].startswith(
        "State utility commission dockets stalled 3 nights, ")
    assert "the source site was down (HTTP 500)" in say(3, "Nightly load: State utility commission dockets: puc failed (exit 1): TX error: HTTP 500")[0]
    assert say(1, "State utility commission dockets: stalled 4 nights: TX")[0].startswith("State utility commission dockets stalled 4 nights, ")
    out = say(3, "Raw file archive uploads: 31 uploads failed (puc_tx), the last: puc_tx/2026-12-23/exportdockets-2026.xlsx: refused")
    assert out[0].startswith("Raw file archive uploads failing 3 nights, ") and "puc_ " not in out[0]
