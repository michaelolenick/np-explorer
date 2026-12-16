"""loader/form5500_detail.py: Schedule H/I financials, Schedule C providers, plan info (rows parsed from the DOL files)."""
from loader import form5500_detail as d


def test_numbers_and_rows():
    assert d._n("1,234") == 1234 and d._n("-480") == -480 and d._n("") is None and d._n("x") is None
    h = {"ACK_ID": "A1", "SCH_H_PLAN_YEAR_BEGIN_DATE": "2024-01-01", "SCH_H_EIN": "26-1501877", "SCH_H_PN": "001",
         "TOT_ASSETS_EOY_AMT": "63936062", "NET_ASSETS_EOY_AMT": "63000000", "TOT_ADMIN_EXPENSES_AMT": "5000",
         "ACCOUNTANT_FIRM_NAME": "Some CPA LLP", "ACCOUNTANT_FIRM_EIN": "123456789"}
    row = d._fin_row("H", 2024, h)
    assert len(row) == len(d.FIN_COLS) and row[0] == "A1" and row[2] == "H" and row[3] == 2024 and row[4] == "261501877"
    assert row[d.FIN_COLS.index("assets_eoy")] == 63936062 and row[d.FIN_COLS.index("auditor_name")] == "Some CPA LLP"
    i = d._fin_row("I", 2023, {"ACK_ID": "A2", "SMALL_TOT_ASSETS_EOY_AMT": "100", "SMALL_ADMIN_SRVC_PROVIDERS_AMT": "7"})
    assert len(i) == len(d.FIN_COLS) and i[2] == "I" and i[d.FIN_COLS.index("admin_expenses")] == 7


def test_provider_and_info_rows():
    r = {"ACK_ID": "A1", "ROW_ORDER": "2", "PROVIDER_OTHER_NAME": "THE BENECON GROUP", "PROVIDER_OTHER_EIN": "231315351",
         "PROVIDER_OTHER_SRVC_CODES": "15 28", "PROVIDER_OTHER_RELATION": "BROKER", "PROVIDER_OTHER_DIRECT_COMP_AMT": "4005"}
    row = d._prov_row("C2", 2024, r)
    assert len(row) == len(d.PROV_COLS) and row[3] == "paid" and row[5] == "231315351" and row[10] == 4005
    assert d._prov_row("C2", 2024, {"ACK_ID": "A1"}) is None
    e = d._prov_row("C1", 2024, {"ACK_ID": "A1", "ROW_ORDER": "1", "PROVIDER_ELIGIBLE_NAME": "X CO", "PROVIDER_ELIGIBLE_EIN": "000000000"})
    assert e[3] == "indirect" and e[5] is None and e[10] is None
    info = d._info_row("5500", 2024, {"ACK_ID": "A1", "TOT_PARTCP_BOY_CNT": "120", "TOT_ACTIVE_PARTCP_CNT": "100", "BUSINESS_CODE": "523900"})
    assert len(info) == len(d.INFO_COLS) and info[2] == 120 and info[3] == 100
    sf = d._info_row("5500-SF", 2024, {"ACK_ID": "A3", "SF_TOT_PARTCP_BOY_CNT": "9", "SF_TOT_ACT_PARTCP_EOY_CNT": "8"})
    assert sf[2] == 9 and sf[3] == 8


def test_service_labels():
    from app import form5500
    assert form5500.service_labels("15 28") == "Recordkeeping and information management; Investment management"
    assert form5500.service_labels("") == "" and form5500.service_labels("99") == ""
