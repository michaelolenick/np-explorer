"""State registries, incremental: only differences are written (temp tables shadow the real ones, fake rows, no network)."""
import datetime as dt

import pytest

from loader import business_registry as br, db


@pytest.fixture
def conn():
    try:
        c = db.connect()
    except Exception:
        pytest.skip("no database")
    for t in ("biz_entities", "biz_people", "biz_names", "biz_runs"):
        c.execute(f"CREATE TEMP TABLE {t} (LIKE public.{t} INCLUDING ALL)")
    c.commit()
    br.ensure_runs(c)            # the temp copy, until the real table has the columns
    yield c
    c.close()


def ent(name, **kw):
    return {"name": name, "name_core": name.lower(), "source": "t", **kw}


def person(name):
    return (name, name.lower(), "Officer", False, None)


def read(conn, ents, people, names=None, **kw):
    d = br.Diff(conn, "ZZ", "t", people=True, names=names is not None, **kw)
    d.batch(ents, people, names)
    d.gone()
    return d.n


def test_only_differences_are_written(conn):
    first = {"1": ent("One", city="A", formed=dt.date(2020, 1, 2)), "2": ent("Two"), "3": ent("Three")}
    n = read(conn, first, {"1": [person("Ann")], "3": [person("Cy")]}, {"2": {("Deux", "deux", "Trade name")}})
    assert (n["added"], n["changed"], n["removed"], n["people"], n["names"]) == (3, 0, 0, 2, 1)
    n = read(conn, first, {"1": [person("Ann")], "3": [person("Cy")]}, {"2": {("Deux", "deux", "Trade name")}})
    assert sum(n.values()) == 0
    with pytest.raises(RuntimeError):                  # a read that lists too little removes nothing
        read(conn, {"1": first["1"]}, {"1": [person("Ann")]})
    second = {"1": ent("One", city="B", formed=dt.date(2020, 1, 2)), "2": ent("Two"), "4": ent("Four"), "5": ent("Five")}
    n = read(conn, second, {"1": [person("Bob")]})
    assert (n["added"], n["changed"], n["removed"]) == (2, 1, 1) and n["people"] == 3    # Ann out, Bob in, Cy out with 3
    assert [r[0] for r in conn.execute("SELECT entity_id FROM biz_entities ORDER BY 1").fetchall()] == ["1", "2", "4", "5"]
    assert [r[0] for r in conn.execute("SELECT name FROM biz_people").fetchall()] == ["Bob"]


def test_a_changed_row_keeps_what_it_does_not_carry(conn):
    br.Diff(conn, "ZZ", "t").batch({"1": ent("One", city="A")})
    d = br.Diff(conn, "ZZ", "t", keep_old=True)
    d.batch({"1": ent("One", status="Active")})
    assert d.n["changed"] == 1
    assert conn.execute("SELECT city, status FROM biz_entities").fetchone() == ("A", "Active")
    d.batch({"1": ent("One")})
    assert d.n["changed"] == 1


def test_one_entity_is_never_split(monkeypatch):
    monkeypatch.setattr(br, "BATCH", 2)
    rows = [{"filing_number": i, "business_name": f"Co {i}", "first_name": "A", "last_name": str(k)} for i in ("1", "2", "3") for k in (1, 2)]
    got = list(br.mapped("pa", iter(rows), br.pa, "entities"))
    assert [sorted(e) for e, _, _ in got] == [["1", "2"], ["3"]] and len(got[0][1]["2"]) == 2


def test_run_marks(conn):
    br.note_run(conn, "t", mark="a", rows=5, wrote=0)
    r = br.run_row(conn, "t")
    assert r["mark"] == "a" and r["checked"]
    before = r["loaded"]
    br.note_run(conn, "t", mark="b", wrote=3, full=True)
    r = br.run_row(conn, "t")
    assert r["loaded"] > before and r["full_read"]


def test_a_rebuilt_zip_with_the_same_data_is_not_new(tmp_path, monkeypatch):
    import zipfile
    from loader import state_files
    monkeypatch.setattr(state_files, "ROOT", tmp_path)
    (tmp_path / "ia").mkdir()
    marks = []
    for year in (2025, 2026):
        with zipfile.ZipFile(state_files.path("ia"), "w") as z:
            z.writestr(zipfile.ZipInfo("x.csv", (year, 1, 1, 0, 0, 0)), "a,b\n")
        marks.append(state_files.content_mark("ia"))
    assert marks[0] == marks[1]
