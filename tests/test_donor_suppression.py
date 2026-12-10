"""A suppressed name (docs/suppression.md) has no donor page and no donor search result (owner, 2026-12-10)."""
import pytest
from fastapi import HTTPException

from app import politics, suppress


def test_suppressed_donor_page_is_gone_and_search_is_empty(monkeypatch):
    monkeypatch.setattr(suppress, "norms", lambda: {"zz suppressed person"})
    monkeypatch.setattr(politics, "PUBLIC", True)
    with pytest.raises(HTTPException) as e:
        politics.donor_page(None, "60189", "zz-suppressed-person")
    assert e.value.status_code == 410
    assert politics.search_donors("ZZ Suppressed Person") == []
