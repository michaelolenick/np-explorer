"""The suppression list also governs the people index search (2026-12-03)."""
from app import suppress


def test_is_suppressed_name_reads_any_order(monkeypatch):
    monkeypatch.setitem(suppress._norms, "at", 9e18)
    monkeypatch.setitem(suppress._norms, "set", {"matthew d read"})
    assert suppress.is_suppressed_name("Matthew D Read") and suppress.is_suppressed_name("READ, MATTHEW D")
    assert not suppress.is_suppressed_name("Matthew Read") and not suppress.is_suppressed_name("")
