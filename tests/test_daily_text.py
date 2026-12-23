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
