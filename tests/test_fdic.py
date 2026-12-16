"""loader/fdic.py parsers and app/fdic.py pages."""
import datetime as dt

from loader import fdic


def test_dates_and_numbers():
    assert fdic._date("01/01/1824") == dt.date(1824, 1, 1) and fdic._date("20240331") == dt.date(2024, 3, 31)
    assert fdic._date("5/28/1934") is None or fdic._date("5/28/1934") == dt.date(1934, 5, 28)
    assert fdic._date("0") is None and fdic._date("") is None and fdic._date(None) is None
    assert fdic._n("12") == 12 and fdic._n(None) is None and fdic._f("1.5") == 1.5 and fdic._f("x") is None
    assert fdic._state("tx") == "TX" and fdic._state("Texas") is None


def test_rows():
    r = {"CERT": 628, "NAME": "JPMorgan Chase Bank, National Association", "CITY": "Columbus", "STALP": "OH", "ACTIVE": 1, "ASSET": 4174631000,
         "ESTYMD": "01/01/1824", "INSDATE": "01/01/1934", "LEI": "7H6GLXDRUGQFU57RNE97", "RSSDHCR": "1039502"}
    row = fdic.inst_row(r)
    assert row[0] == 628 and row[5] == "OH" and row[9] is True and row[10] is None and row[23] == 4174631000 and row[19] == "7H6GLXDRUGQFU57RNE97"
    closed = fdic.inst_row({"CERT": 10, "NAME": "Northeast Bank of Sanford", "ACTIVE": 0, "ENDEFYMD": "12/31/1990"})
    assert closed[9] is False and closed[10] == dt.date(1990, 12, 31)
    f = fdic.fail_row({"ID": "1", "NAME": "FON DU LAC STATE BANK", "PSTALP": "IL", "FAILDATE": "5/28/1934", "BIDNAME": "0", "BIDSTATE": "0", "COST": None})
    assert f[0] == 1 and f[5] == "IL" and f[6] == dt.date(1934, 5, 28) and f[13] is None and f[15] is None
    fin = fdic.fin_row({"CERT": 10004, "REPDTE": "20240331", "ASSET": 232953, "ROA": 0.41, "NUMEMP": 41})
    assert fin[0] == 10004 and fin[1] == dt.date(2024, 3, 31) and fin[2] == 232953 and fin[8] == 41
    sod = fdic.sod_row({"YEAR": 2024, "UNINUMBR": 6394, "CERT": 10004, "STALPBR": "WI", "DEPSUMBR": 82350, "BKMO": 1})
    assert sod[0] == 2024 and sod[1] == 6394 and sod[7] == "WI" and sod[11] == 82350 and sod[12] is True


def test_enforcement_lists():
    assert fdic._list("Harry C. Calcutt;William Green;") == ["Harry C. Calcutt", "William Green"]
    assert fdic._sum("35,000;") == 35000 and fdic._sum("0;0;") == 0 and fdic._sum("N/A;") is None
