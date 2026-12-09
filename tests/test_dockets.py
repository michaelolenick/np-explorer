"""Docket intake: synthetic files in a temp root become cases, parties, events, charges and documents; same bytes load once."""
import json
import os
import time

import pytest

from loader import dockets, db


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(dockets, "ROOT", tmp_path)
    (tmp_path / "incoming").mkdir()
    return tmp_path


def put(root, rel, data):
    p = root / "incoming" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode())
    os.utime(p, (time.time() - 600, time.time() - 600))


def test_json_csv_document_and_duplicate(root):
    src = "zz-test-county"
    conn = db.connect()
    dockets.ensure(conn)
    for q in ("DELETE FROM dockets.documents WHERE source = %s", "DELETE FROM dockets.cases WHERE source = %s",
              "DELETE FROM dockets.files WHERE source = %s"):
        conn.execute(q, (src,))
    conn.commit()
    case = {"Case Number": "24-CV-0001", "Style": "ACME INC v. DOE, JANE", "Filed Date": "03/04/2024", "Case Type": "Civil",
            "parties": [{"Party Name": "ACME INC", "Role": "Plaintiff"}, {"Party Name": "DOE, JANE", "Role": "Defendant"}],
            "Docket Entries": [{"Date": "03/05/2024", "Description": "Summons issued", "Amount": "$25.00"}],
            "charges": [{"Statute": "35-43-4-2", "Description": "Theft", "Level": "F6"}]}
    put(root, f"{src}/cases.json", json.dumps([case]))
    put(root, f"{src}/events.csv", "Case No,Date,Description\n24-CV-0001,04/01/2024,Answer filed\n24-CV-0001,04/01/2024,Answer filed\n")
    put(root, f"{src}/24-CV-0001/complaint.pdf", b"%PDF-1.4 fake")
    put(root, f"{src}/notes.csv", "foo,bar\n1,2\n")
    out = dockets.run(settle=0)
    assert out["failed"] == 0 and out["loaded"] == 3 and out["document"] == 1
    r = lambda q: conn.execute(q, (src,)).fetchone()[0]  # noqa: E731
    base = "FROM dockets.{t} x JOIN dockets.cases c ON c.id = x.case_id WHERE c.source = %s"
    assert r("SELECT count(*) FROM dockets.cases WHERE source = %s") == 1
    assert r("SELECT count(*) " + base.format(t="parties")) == 2
    assert r("SELECT count(*) " + base.format(t="events")) == 2          # summons + one deduped answer
    assert r("SELECT count(*) " + base.format(t="charges")) == 1
    assert r("SELECT count(*) FROM dockets.documents WHERE source = %s AND case_id IS NOT NULL") == 1
    assert r("SELECT count(*) FROM dockets.raw_rows rr JOIN dockets.files f ON f.id = rr.file_id WHERE f.source = %s") == 1
    put(root, f"{src}/again/cases.json", json.dumps([case]))
    assert dockets.run(settle=0)["duplicate"] == 1
    assert list((root / "archive").rglob("cases.json"))
    for q in ("DELETE FROM dockets.documents WHERE source = %s", "DELETE FROM dockets.cases WHERE source = %s",
              "DELETE FROM dockets.files WHERE source = %s"):
        conn.execute(q, (src,))
    conn.commit()


def test_bad_file_goes_to_failed(root):
    put(root, "zz-test-county/bad.zip", b"not a zip")
    out = dockets.run(settle=0)
    assert out["failed"] == 1 and (root / "failed" / "zz-test-county" / "bad.zip").exists()
    conn = db.connect()
    conn.execute("DELETE FROM dockets.files WHERE source = 'zz-test-county'")
    conn.commit()
