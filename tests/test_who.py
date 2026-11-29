"""People everywhere (app/who.py): name keys, variants, labeling, grouping, the results pages."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import db, who
from app.main import app

client = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def _pool():
    db.pool.open(wait=True)


@pytest.fixture(autouse=True)
def _index_ready(monkeypatch):
    monkeypatch.setattr(who, "ready", lambda: True)


def row(i, src, name, first, last, **kw):
    r = dict(id=i, src=src, ref=str(i), name=name, first=first, last=last, mid="", sk=who.__dict__.get("_k", "dokuchaov"), org=None, org_key=None,
             role=None, state=None, city=None, addr_key=None, birth=None, y1=None, y2=None, amount=None, rank=1)
    r.update(kw)
    return r


def test_surname_key_folds_transliterations():
    with db.conn() as c:
        keys = {c.execute("SELECT pk_skey(%s) k", (n,)).fetchone()["k"]
                for n in ("Dokuchaev", "Dokuchayev", "Dokuchaiev", "Dokuchaeva", "DOKUCHAYEVA")}
    assert len(keys) == 1


def test_parts_handle_comma_form_and_suffixes():
    with db.conn() as c:
        f = lambda n: c.execute("SELECT pk_parts(%s) p", (n,)).fetchone()["p"]  # noqa: E731
    assert f("DOKUCHAYEVA, ANNA I") == ["anna", "dokuchayeva", "i"]
    assert f("Mr Andrey Dokuchaev") == ["andrey", "dokuchaev", ""]
    assert f("Michael J. Olenick III")[:2] == ["michael", "olenick"]


def test_first_name_variants():
    v = who.first_variants("andy")
    for n in ("andrew", "andrei", "andrey", "andriy", "andre", "drew"):
        assert n in v
    assert "andrea" not in v                               # a different name
    assert who.first_variants("bill")["william"] == "nickname"
    assert who.first_variants("mike").get("mikhail")


def test_tiers_label_exact_variants_and_spellings():
    v = who.first_variants("andy")
    t = lambda f, l: who.tier({"first": f, "last": l}, "andy", "dokuchayev", v)  # noqa: E731
    assert t("andy", "dokuchayev")[0] == 1
    assert t("andrew", "dokuchayev") == (2, "given name: nickname")
    assert t("andrei", "dokuchayev")[0] == 2
    assert t("andrei", "dokuchaev")[0] == 4                # surname spelled differently
    assert t("a", "dokuchayev")[0] == 3
    assert t("zed", "dokuchayev")[0] == 5


def test_grouping_by_company_address_birth_and_city():
    a = row(1, "sos", "ANDREI DOKUCHAEV", "andrei", "dokuchaev", org_key="FL:P1", addr_key="316sanlorenzoave|34287")
    b = row(2, "agent", "ANDREI DOKUCHAEV", "andrei", "dokuchaev", org_key="FL:P1")
    c = row(3, "ukpsc", "Mr Andrey Dokuchaev", "andrey", "dokuchaev", org_key="13971306", birth=198102)
    d = row(4, "sos", "ANDREI DOKUCHAEV", "andrei", "dokuchaev", org_key="FL:P2", addr_key="316sanlorenzoave|34287")
    e = row(5, "sos", "ANDREI X DOKUCHAEV", "andrei", "dokuchaev", mid="x", org_key="FL:P2")
    e2 = row(6, "sos", "ANDREI Y DOKUCHAEV", "andrei", "dokuchaev", mid="y", org_key="FL:P2")
    groups = who.group_rows([a, b, c, d, e, e2])
    sets = sorted(sorted(r["id"] for r in g) for g in groups)
    assert any({1, 2, 4} <= set(g) for g in sets)         # same company, and same address
    assert [3] in sets                                    # the UK Andrey shares nothing with them
    assert not any(5 in g and 6 in g for g in sets)         # different middle initials never join


def test_who_page_renders_variants_groups_and_not_searched(monkeypatch):
    v = who.first_variants("andy")
    rows = [row(1, "sos", "ANDREI DOKUCHAEV", "andrei", "dokuchaev", org="AD TECHNOLOGY SERVICES INC", org_key="FL:P22000087320",
                role="state registration: P", state="FL", city="North Port", ref="FL|P22000087320"),
            row(2, "ukpsc", "Mr Andrey Dokuchaev", "andrey", "dokuchaev", org="X LTD", org_key="13971306", birth=198102,
                role="UK person with significant control", state="England")]
    monkeypatch.setattr(who, "fetch", lambda *a, **k: (rows, False))
    monkeypatch.setattr(who, "fec_rows", lambda *a, **k: ([], False))
    monkeypatch.setattr(who, "nine_ninety", lambda *a, **k: [])
    r = client.get("/who?q=andy+dokuchayev")
    assert r.status_code == 200
    h = r.text
    assert "Andrei Dokuchaev" in h or "ANDREI DOKUCHAEV" in h or "Andrei Dokuchaev".upper() in h.upper()
    assert "given name: spelling" in h                     # Andrei for Andy is labeled
    assert "Companies and registrations" in h
    assert "What was not searched" in h and "Form 5500" in h
    assert "/business/FL/P22000087320" in h                # the record links to its page
    assert "/who/company?key=FL%3AP22000087320" in h       # and the company is clickable


def test_who_page_empty_and_no_query():
    assert client.get("/who").status_code == 200
    r = client.get("/who?q=zzzxqv+qqqqzzz")
    assert r.status_code == 200 and "No record names" in r.text


def test_search_page_has_the_summary_when_other_records_exist(monkeypatch):
    rows = [row(1, "sos", "ANDREI DOKUCHAEV", "andrei", "dokuchaev", org="AD TECHNOLOGY SERVICES INC", state="FL")]
    monkeypatch.setattr(who, "fetch", lambda *a, **k: (rows, False))
    monkeypatch.setattr(who, "fec_rows", lambda *a, **k: ([], False))
    r = client.get("/search?q=andrei+dokuchaev&type=name")
    assert r.status_code == 200 and "See every record, grouped by person" in r.text


def test_looks_like_person():
    assert who.looks_like_person("andy dokuchayev")
    assert not who.looks_like_person("Walmart Inc")
    assert not who.looks_like_person("harvard university")
    assert not who.looks_like_person("madoff")


def test_company_page_lists_people_and_links_back(monkeypatch):
    d = who.company("FL:P22000087320")
    if not d:
        pytest.skip("people index not loaded here")
    assert d["name"] == "AD TECHNOLOGY SERVICES INC" and len(d["rows"]) >= 4
    h = client.get("/who/company?key=FL%3AP22000087320").text
    assert "AD TECHNOLOGY SERVICES INC" in h and "/who/person/" in h


def test_person_page_for_a_row_in_the_index():
    r = who.search("andrei dokuchaev")
    cards = [c for c in r["cards"] if c["anchor"]]
    if not cards:
        pytest.skip("people index not loaded here")
    h = client.get(f"/who/person/{cards[0]['anchor']}")
    assert h.status_code == 200 and "records tied together" in h.text
