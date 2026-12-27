"""loader.cms update: only newer files are loaded, older ones refused. No network."""
import pytest

from loader import cms


def test_changed_files():
    live = {"hac": ("u", "2026-12-01"), "nh_owners": ("u", "2026-11-01")}
    assert cms.changed_files(live, {"hac": "2026-11-01", "nh_owners": "2026-11-01"}) == {"hac"}
    assert cms.changed_files(live, {"hac": "2026-12-01", "nh_owners": "2026-11-01"}) == set()
    with pytest.raises(RuntimeError):
        cms.changed_files(live, {"hac": "2027-01-01"})
    assert cms.groups_for({"hac"}) == ["hospitals"] and cms.groups_for({"nh_providers"}) == ["nh_providers", "owners"]


def test_older_local_files_are_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(cms, "RAW", tmp_path)
    with pytest.raises(RuntimeError):
        cms.refuse_old_files({}, ["nh_penalties"])                    # no date: unknown age
    (tmp_path / "nh_penalties.date").write_text("2026-11-01")
    with pytest.raises(RuntimeError):
        cms.refuse_old_files({"nh_penalties": "2026-12-01"}, ["nh_penalties"])
    assert cms.refuse_old_files({"nh_penalties": "2026-11-01"}, ["nh_penalties"]) == {"nh_penalties": "2026-11-01"}


def test_hospital_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(cms, "RAW", tmp_path)
    files = {"hospitals": "Facility ID,Facility Name,State\n010001,Zzqx Hospital,AL\n", "hvbp": "Facility ID,Fiscal Year,Total Performance Score\n010001,2026,31.5\n",
             "hac": "Facility ID\n", "hrrp": "Facility ID,Excess Readmission Ratio\n010001,1.2\n010001,0.9\n",
             "hosp_enrollments": "CCN,PROVIDER TYPE TEXT,ENROLLMENT ID,PROPRIETARY NONPROFIT\n010001,PART A PROVIDER - HOSPITAL,O1,N\n"}
    for name, text in files.items():
        (tmp_path / f"{name}.csv").write_text(text)
    rows, readm = cms.hospital_rows()
    row = dict(zip(cms.HOSP_COLS.split(","), rows[0]))
    assert len(rows[0]) == len(cms.HOSP_COLS.split(",")) and len(readm) == 2
    assert row["hvbp_score"] == 31.5 and row["readm_penalized"] == 1 and row["enrollment_id"] == "O1" and row["nonprofit"] is True
