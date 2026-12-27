"""loader.fdadevice update: a fake openFDA; only differences are written, into TEMP copies of the tables, rolled back."""
import datetime as dt

import pytest

from loader import db, fdadevice as fd


def _k(k="K999001", firm="Zzqx Devices, Inc.", day="2026-12-01"):
    return {"k_number": k, "applicant": firm, "decision_date": day, "product_code": "ZZQ", "device_name": "Zzqx"}


def test_search_follows_next_link(monkeypatch):
    class R:
        def __init__(self, ids, nxt):
            self.status_code, self.links = 200, {"next": {"url": nxt}} if nxt else {}
            self._d = {"meta": {"results": {"total": 2}}, "results": ids}

        def json(self):
            return self._d

        def raise_for_status(self):
            pass

    monkeypatch.setattr(fd.fetch, "get", lambda url, **kw: R(["b"], None) if url == "N" else R(["a"], "N"))
    assert fd.search("510k", "x:1") == ["a", "b"]


class Shadow:
    """The loader's SQL, pointed at TEMP copies."""

    def __init__(self, c):
        self.c = c

    def execute(self, sql, *a):
        return self.c.execute(sql.replace("fdadevice.", "pg_temp.s_"), *a)

    def cursor(self):
        return self.c.cursor()


def test_apply_writes_only_differences():
    conn = db.connect()
    try:
        conn.execute("SET statement_timeout = '60s'")
        for t in ("clearances", "recalls", "enforcement", "product_codes", "recall_k", "firms"):
            conn.execute(f"CREATE TEMP TABLE s_{t} (LIKE fdadevice.{t} INCLUDING DEFAULTS INCLUDING INDEXES)")
        sh = Shadow(conn)

        def run(name, recs, gone=()):
            out = fd.apply(sh, {name: (fd._rows(name, recs)[0], list(gone))})[name]
            conn.execute("DROP TABLE IF EXISTS t_clearances, t_recalls, t_enforcement, t_product_codes, t_firms")
            return out

        assert run("classification", [{"product_code": "ZZQ", "device_name": "Zzqx"}]) == (1, 0, 0)
        assert run("510k", [_k(), _k("K999002")]) == (2, 0, 0)
        assert run("510k", [_k(), _k("K999002")]) == (0, 0, 0)
        rec = {"product_res_number": "Z-9999-99", "recalling_firm": "Zzqx Devices, Inc.", "product_code": "ZZQ", "res_event_number": "1", "k_numbers": ["K999001"]}
        assert run("recall", [rec]) == (1, 0, 0)
        assert run("enforcement", [{"recall_number": "Z-9999-99", "classification": "Class I"}]) == (1, 0, 0)
        assert run("recall", [rec]) == (0, 0, 0)       # the class joined from enforcement is not overwritten by the recall record
        assert conn.execute("SELECT clearances, recall_products, class1_events FROM s_firms").fetchall() == [(2, 1, 1)]
        assert conn.execute("SELECT clearances, recalls FROM s_product_codes").fetchall() == [(2, 1)]
        assert run("510k", [], ["K999002"]) == (0, 0, 1)
        assert conn.execute("SELECT clearances FROM s_firms").fetchall() == [(1,)]
        assert conn.execute("SELECT k_number FROM s_recall_k").fetchall() == [("K999001",)]
    finally:
        conn.rollback()
        conn.close()


def test_older_files_are_refused(tmp_path, monkeypatch):
    class Conn:
        def execute(self, sql):
            return self

        def fetchall(self):
            return [("510k", "2026-12-25")]

    monkeypatch.setattr(fd, "RAW", tmp_path)
    (tmp_path / "510k.date").write_text("2026-12-01")
    with pytest.raises(RuntimeError):
        fd.refuse_old_files(Conn())
    (tmp_path / "510k.date").write_text("2026-12-25")
    fd.refuse_old_files(Conn())
