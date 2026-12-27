"""loader.clinicaltrials update: only differences are written; fake API, TEMP copies of the tables, rolled back."""
import copy
import datetime as dt

import pytest

from loader import clinicaltrials as ct, db
from tests.test_clinicaltrials import STUDY


def _study(nct, sponsor="Test Sponsor Zzqx", conds=("Zzqx Fever",), city="Bethesda", last="2026-12-01"):
    s = copy.deepcopy(STUDY)
    s["hasResults"] = True
    p = s["protocolSection"]
    p["identificationModule"]["nctId"] = nct
    p["statusModule"]["lastUpdatePostDateStruct"] = {"date": last}
    p["sponsorCollaboratorsModule"]["leadSponsor"]["name"] = sponsor
    p["conditionsModule"]["conditions"] = list(conds)
    p["contactsLocationsModule"]["locations"][0]["city"] = city
    return s


def test_query_asks_only_for_updates(monkeypatch):
    urls = []
    monkeypatch.setattr(ct, "_get", lambda url, timeout=0: urls.append(url) or b'{"studies": []}')
    assert ct.fetch_since(dt.date(2026, 12, 19)) == []
    assert "RANGE%5B2026-12-19%2CMAX%5D" in urls[0]


def test_apply_writes_only_differences():
    conn = db.connect()
    try:
        # temp tables shadow the live ones for this connection only
        conn.execute("CREATE SCHEMA IF NOT EXISTS ct")
        conn.execute("SET statement_timeout = '60s'")
        real = ct.apply

        class Shadow:
            def __init__(self, c):
                self.c = c

            def execute(self, sql, *a):
                return self.c.execute(sql.replace("ct.", "pg_temp.s_"), *a)

            def cursor(self):
                return self.c.cursor()

        for t in ("studies", "locations", "study_conditions", "sponsors", "conditions"):
            conn.execute(f"CREATE TEMP TABLE s_{t} (LIKE ct.{t} INCLUDING INDEXES)")
        sh = Shadow(conn)

        def run(studies, gone=()):
            out = real(sh, studies, gone, today=dt.date(2026, 12, 27))
            for t in ("t_st", "t_loc", "t_sc", "t_changed", "t_sponsors", "t_conditions"):
                conn.execute(f"DROP TABLE IF EXISTS {t}")
            return out

        a, b = _study("NCT99999001"), _study("NCT99999002", city="Rockville")
        assert run([a, b]) == {"added": 2, "changed": 0, "deleted": 0, "aged": 0}
        assert run([a, b]) == {"added": 0, "changed": 0, "deleted": 0, "aged": 0}
        moved = _study("NCT99999002", city="Boston", conds=("Other Zzqx",))
        assert run([a, moved]) == {"added": 0, "changed": 1, "deleted": 0, "aged": 0}
        assert conn.execute("SELECT ckey, studies FROM s_conditions ORDER BY 1").fetchall() == [("other zzqx", 1), ("zzqx fever", 1)]
        assert conn.execute("SELECT studies FROM s_sponsors").fetchall() == [(2,)]
        assert run([], ["NCT99999002"])["deleted"] == 1
        assert conn.execute("SELECT ckey FROM s_conditions").fetchall() == [("zzqx fever",)]
        assert conn.execute("SELECT count(*) FROM s_locations").fetchone()[0] == 1
    finally:
        conn.rollback()
        conn.close()


def test_older_pages_are_refused(tmp_path, monkeypatch):
    class Conn:
        def execute(self, sql):
            return self

        def fetchone(self):
            return ("617293|2026-12-22T10:00:05",)

    monkeypatch.setattr(ct, "RAW", tmp_path)
    (tmp_path / "total.txt").write_text("616730|2026-12-17T10:00:07")
    with pytest.raises(RuntimeError):
        ct.refuse_old_pages(Conn())
    (tmp_path / "total.txt").write_text("617293|2026-12-22T10:00:05")
    ct.refuse_old_pages(Conn())
