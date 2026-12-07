"""Regulations.gov loader: commenter extraction keeps organizations and drops private individuals (no network)."""
from loader import regs


def test_commenter_keeps_organizations_only():
    assert regs.commenter("Comment submitted by Kansas Department of Health and Environment (KDHE)") == "Kansas Department of Health and Environment"
    assert regs.commenter("Comment submitted by ONE Future Coalition") == "ONE Future Coalition"
    assert regs.commenter("Comment from Acme Energy, LLC") == "Acme Energy, LLC"
    assert regs.commenter("Comment submitted by Joe Huber") is None
    assert regs.commenter("Comment submitted by Anonymous Anonymous") is None
    assert regs.commenter("Public Submission") is None and regs.commenter(None) is None
    assert regs.norm("Acme Energy, LLC") == "acme energy llc"


def test_nightly_is_harmless_without_a_key(monkeypatch, capsys):
    monkeypatch.setattr(regs, "KEY", "")
    assert regs.need_key() is True
    assert "api.data.gov" in capsys.readouterr().out
