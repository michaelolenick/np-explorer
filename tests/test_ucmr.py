"""loader/ucmr.py parsers and app/ucmr.py pages."""
import datetime as dt

from loader import ucmr as uc


def test_helpers():
    assert uc._num("0.004") == 0.004 and uc._num("") is None and uc._num("x") is None
    assert uc._date("9/27/2023") == dt.date(2023, 9, 27) and uc._date("") is None
    assert "PFOA" in uc.PFAS and "lithium" not in uc.PFAS


def test_read_round(tmp_path, monkeypatch):
    d = tmp_path / "ucmr5-occurrence-data"
    d.mkdir()
    head = "PWSID\tPWSName\tSize\tFacilityID\tFacilityName\tFacilityWaterType\tSamplePointID\tSamplePointName\tSamplePointType\tAssociatedFacilityID\tAssociatedSamplePointID\tCollectionDate\tSampleID\tContaminant\tMRL\tUnits\tMethodID\tAnalyticalResultsSign\tAnalyticalResultValue\tSampleEventCode\tMonitoringRequirement\tRegion\tState\tUCMR1SampleType"
    def row(c, sign, val, date):
        return f"010106001\tTest Water\tL\t1\tF\tGU\tTP1\tEP\tEP\t\t\t{date}\tS1\t{c}\t0.004\tug/L\tEPA 533\t{sign}\t{val}\tSE1\tAM\t1\tCT\t"
    (d / "UCMR5_All.txt").write_text("\n".join([head, row("PFOA", "<", "", "1/2/2024"), row("PFOA", "=", "0.012", "3/4/2024"), row("PFOA", "=", "0.02", "2/3/2024")]) + "\n", encoding="latin-1")
    monkeypatch.setattr(uc, "RAW", tmp_path)
    res, sysd = uc.read_round(5)
    x = res[("010106001", "PFOA")]
    assert x[2] == 3 and x[3] == 2 and x[4] == 0.02 and x[5] == dt.date(2024, 3, 4) and sysd["010106001"][0] == "Test Water"


def test_pages():
    from starlette.testclient import TestClient

    from app import db, main
    db.pool.open(wait=True)
    client = TestClient(main.app)
    for path in ("/water", "/water?q=boston", "/water?state=NC", "/water/system/010106001"):
        assert client.get(path).status_code in (200, 404), path
    assert client.get("/water/system/zz").status_code == 404
