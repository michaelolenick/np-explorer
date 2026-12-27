"""loader/usaspending.py incremental: which files to apply, and the arithmetic."""
import datetime as dt
from decimal import Decimal

from loader import usaspending as u

D = dt.date


def g(**kw):
    return lambda k: kw.get(k, "")


def test_history_adds_up_by_fiscal_year():
    rows = [{"action_date": "2025-09-30", "federal_action_obligation": 0.1},
            {"action_date": "2025-10-01", "federal_action_obligation": 0.2},
            {"action_date": "2026-03-01", "federal_action_obligation": 0.1},
            {"action_date": "2026-03-02", "federal_action_obligation": None}]
    assert u.by_year(rows) == {2025: (Decimal("0.1"), 1, D(2025, 9, 30), D(2025, 9, 30)),
                               2026: (Decimal("0.3"), 3, D(2025, 10, 1), D(2026, 3, 2))}


def test_only_lines_the_source_changed_count():
    last = D(2026, 11, 6)
    assert not u.changed_since(g(last_modified_date="2026-09-01"), "contract", last)
    assert u.changed_since(g(last_modified_date="2026-09-01", awarding_agency_name="Department of Defense"), "contract", last)
    assert u.changed_since(g(last_modified_date="2026-11-05"), "assistance", last)
    assert u.changed_since(g(correction_delete_ind="D"), "assistance", last)


def test_deletion_keys():
    assert u.deleted_key(g(award_id_fain="U1", awarding_sub_agency_code="7526"), "assistance") == "ASST_NON_U1_7526"
    assert u.deleted_key(g(contract_transaction_unique_key="9700_9700_0001_0_W56_0"), "contract") == "CONT_AWD_0001_9700_W56_9700"
    assert u.deleted_key(g(contract_transaction_unique_key="x"), "contract") is None


def test_plan_applies_each_file_once_and_never_an_older_one():
    listed = ["FY2026_All_Contracts_Full_20261219.zip", "FY(All)_All_Contracts_Delta_20261216.zip"]
    runs = [(2026, "contract", "FY2026_All_Contracts_Full_20261106.zip", None)]
    assert u.plan(listed, runs, 2027) == [("full", 2026, "contract", listed[0]),
                                          ("delta", 0, "contract", listed[1], D(2026, 11, 6), D(2026, 11, 6))]
    runs += [(2026, "contract", listed[0], None), (0, "contract", listed[1], D(2026, 12, 4))]
    assert u.plan(listed, runs, 2027) == []
    assert u.plan(["FY2026_All_Contracts_Full_20261106.zip", "FY(All)_All_Contracts_Delta_20261115.zip"], runs, 2027) == []
    nxt = "FY(All)_All_Contracts_Delta_20260116.zip".replace("2026011", "2027011")
    assert u.plan([nxt], runs, 2027) == [("delta", 0, "contract", nxt, D(2026, 12, 5), D(2026, 12, 16))]


def test_stage_row_keeps_organizations_only():
    line = {"assistance_award_unique_key": "A", "action_date_fiscal_year": "2026", "federal_action_obligation": "5.5"}
    get = lambda row, k: row.get(k, "")   # noqa: E731
    assert u._stage_row(get, {**line, "record_type_code": "3"}, "assistance") is None
    assert u._stage_row(get, {**line, "record_type_code": "2"}, "assistance")[:4] == ("A", "assistance", 2026, 5.5)


def test_classify_change_lines():
    last, ours = D(2026, 11, 6), (1, Decimal("10.00"))
    old = ("2026-10-01", "2026-10-01", False, 10.0)
    new = ("2026-11-20", "2026-11-20", False, 5.0)
    assert u.classify("contract", last, ours, False, [old]) == "same"                    # only re-processed
    assert u.classify("contract", last, ours, False, [old, new]) == "history"            # never added on
    assert u.classify("contract", last, None, False, [new]) == "direct"                  # a year we do not hold
    assert u.classify("contract", last, ours, False, [("2026-11-20", "2026-10-01", False, 10.0)]) == "same"   # corrected, same money
    assert u.classify("contract", last, ours, False, [("2026-11-20", "2026-10-01", False, 12.0)]) == "history"
    assert u.classify("contract", last, ours, True, [old]) == "history"                  # something was deleted
    late = ("2026-09-01", "2026-09-01", True, 1.0)                                       # Defense: published 90 days late
    assert u.classify("contract", last, ours, False, [late]) == "history"

