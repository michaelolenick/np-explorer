"""USPTO patents newer than PatentsView: weekly grant front pages (Patent Grant Bibliographic Text, PTBLXML) for
grants after PatentsView's last (PVGPATDIS runs through 2025-12-31), and daily patent assignments (PASDL) after
the yearly assignment dataset (ECORSEXC runs through early April 2026). Into the same pat_* rows loader/patents.py
fills; bulk files only (loader/uspto.py lists and downloads them).

- Grants (PTBLXML, ipgbYYYYMMDD_wkNN.zip, the newest revision _rN of each week): number, type, kind, grant and
  filing dates, title, abstract, claim count; assignees, inventors and CPC subclasses (the first group listed
  under each), as loader/patents.py stores them (seq from 0; state only for US places). Same window: filed in the
  last 20 years (uspto.CUTOFF).
- No disambiguation in these files, so the ids are borrowed: an assignee gets the PatentsView assignee_id of the
  same core name (loader/recalls.core) and country when exactly one id has it; an inventor gets the PatentsView
  inventor_id of the same normalized name who has a patent with that same assignee id, when exactly one does.
  Others keep no id (their patents show, but no assignee or inventor page counts them). A later PatentsView
  release replaces these rows, and loader/patents.py rows are never overwritten from here.
- Assignments (PASDL, adYYYYMMDD.zip): documents naming a patent on FURP, rf_id = reel * 10000 + frame as in
  ECORSEXC; the type is the one ECORSEXC gave the same conveyance text, else convey_type(); employer_assign when
  every assignor reads as a person ("LAST, FIRST") in an assignment of the assignor's interest.
- Summaries for the assignees and inventors these files touched are recomputed in place (summaries), not
  rebuilt and swapped. Batches of BATCH documents, committed; every row records PTBLXML or PASDL and the file's
  release date. Loaded files are recorded in uspto_runs, so the weekly refresh only loads new files.

Usage: .venv/bin/python -m loader.patents_xml grants | assignments [K N] | ids | summaries | refresh | all
"""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import sys
import time

from lxml import etree

from loader import db, uspto
from loader.patents import PERSON_TYPES, patent_number
from loader.uspto import clean, date_any, log

PG, PA = "PTBLXML", "PASDL"
PV_TO = dt.date(2025, 12, 31)           # PatentsView's last grant date (PVGPATDIS productToDate)
BATCH = 5000
PCOLS = ["patent_id", "patent_type", "kind", "granted", "title", "abstract", "num_claims", "filed", "application_id",
         "withdrawn", "src_product", "src_file", "src_date"]
ACOLS = ["patent_id", "seq", "assignee_id", "name", "name_core", "is_person", "assignee_type", "city", "state",
         "country", "src_product", "src_date"]
ICOLS = ["patent_id", "seq", "inventor_id", "first_name", "last_name", "name_norm", "city", "state", "country",
         "src_product", "src_date"]
CCOLS = ["patent_id", "subclass", "cpc_group", "seq", "src_product", "src_date"]
PARSER = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False, recover=True, huge_tree=True)
BIZ = re.compile(r"\b(INC|LLC|LTD|CORP|CORPORATION|COMPANY|CO|GMBH|AG|SA|BV|NV|PLC|LP|LLP|UNIVERSITY|TRUST|BANK|"
                 r"KAISHA|LIMITED|FOUNDATION|INSTITUTE|HOLDINGS?|GROUP)\b\.?")


def _t(el, path: str) -> str | None:
    if el is None:
        return None
    x = el.find(path)
    v = " ".join("".join(x.itertext()).split()) if x is not None else ""
    return v or None


def _files(product: str) -> list[dict]:
    d = json.loads((uspto.DATA / f"product_{product}.json").read_text())
    return d["bulkDataProductBag"][0]["productFileBag"]["fileDataBag"]


# --- grants ------------------------------------------------------------------------------------------------------

def _place(addr) -> tuple[str | None, str | None, str | None]:
    city, st, country = clean(_t(addr, "city"), 100), clean(_t(addr, "state"), 10), clean(_t(addr, "country"), 10)
    country = country or ("US" if st else None)
    return city, st if country == "US" else None, country


def grant(doc: bytes, src_file: str, src: dt.date | None):
    """One grant's rows: (patent, assignees, inventors, cpc), or None for a grant outside the window."""
    from app.names import normalize_name
    from loader.recalls import core
    root = etree.fromstring(doc, PARSER)
    if root is None:
        return None
    b = root.find("us-bibliographic-data-grant")
    pub = b.find("publication-reference/document-id") if b is not None else None
    pid = patent_number(_t(pub, "doc-number"))
    g = date_any(_t(pub, "date"))
    if not pid or not g or g <= PV_TO:
        return None
    app = b.find("application-reference")
    filed = date_any(_t(app, "document-id/date"))
    if (filed or g) < uspto.CUTOFF:
        return None
    pat = (pid, clean(app.get("appl-type") if app is not None else None, 20), clean(_t(pub, "kind"), 4), g,
           clean(_t(b, "invention-title"), 2000), (_t(root, "abstract") or "")[:20000] or None,
           int(_t(b, "number-of-claims")) if (_t(b, "number-of-claims") or "").isdigit() else None, filed,
           clean(_t(app, "document-id/doc-number"), 20), False, PG, src_file, src)
    assignees = []
    for k, a in enumerate(b.iterfind("assignees/assignee")):
        ab = a.find("addressbook")
        org = clean(_t(ab, "orgname"), 500)
        nm = org or " ".join(x for x in (clean(_t(ab, "first-name"), 200), clean(_t(ab, "last-name"), 200)) if x) or None
        t = int(_t(ab, "role")) if (_t(ab, "role") or "").isdigit() else None
        person = not org or (t is not None and t % 10 in PERSON_TYPES)
        city, st, country = _place(ab.find("address") if ab is not None else None)
        assignees.append((pid, k, None, nm, None if person else (core(nm)[:500] or None), person, t, city, st, country,
                          PG, src))
    inventors = []
    invs = b.findall("us-parties/inventors/inventor") or b.findall("parties/inventors/inventor")
    for k, i in enumerate(invs):
        ab = i.find("addressbook")
        first, last = clean(_t(ab, "first-name"), 200), clean(_t(ab, "last-name"), 200)
        city, st, country = _place(ab.find("address") if ab is not None else None)
        inventors.append((pid, k, None, first, last, normalize_name(" ".join(x for x in (first, last) if x)) or None,
                          city, st, country, PG, src))
    cpc, seen = [], set()
    for k, c in enumerate(b.iterfind("classifications-cpc//classification-cpc")):
        sub = "".join(_t(c, x) or "" for x in ("section", "class", "subclass"))
        if len(sub) != 4 or sub in seen:
            continue
        seen.add(sub)
        cpc.append((pid, sub, clean(f"{sub}{_t(c, 'main-group') or ''}/{_t(c, 'subgroup') or ''}", 40), k, PG, src))
    return pat, assignees, inventors, cpc


def documents(path, member_suffix: str = ".xml"):
    """The grant documents of a weekly file (one XML document per grant, concatenated), as bytes, streamed."""
    p = subprocess.Popen(["unzip", "-p", str(path), f"*{member_suffix}"], stdout=subprocess.PIPE)
    buf: list[bytes] = []
    try:
        for line in p.stdout:
            if line.startswith(b"<?xml") and buf:
                yield b"".join(buf)
                buf = []
            buf.append(line)
        if buf:
            yield b"".join(buf)
    finally:
        p.stdout.close()
        p.wait()


def _stage(conn, table: str, like: str, cols: list[str], rows_: list) -> None:
    conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {table} (LIKE {like} INCLUDING DEFAULTS)")
    conn.execute(f"TRUNCATE {table}")
    with conn.cursor() as cur, cur.copy(f"COPY {table} ({', '.join(cols)}) FROM STDIN") as cp:
        for r in rows_:
            cp.write_row(r)


def load_grant_file(name: str, status=log) -> dict:
    t0 = time.time()
    path = uspto.need(PG, name)
    src = uspto.file_date(PG, name)
    src_file = re.sub(r"_wk\d+(_r\d+)?\.zip$", ".xml", name)
    n = {"grants": 0, "new": 0, "updated": 0}
    pats, asg, inv, cpc = [], [], [], []
    with db.connect() as conn:
        conn.execute("SET work_mem = '64MB'")

        def go():
            if not pats:
                return
            _stage(conn, "stage_pat_xml", "pat_patents", PCOLS, pats)
            # PatentsView rows are never replaced from here; a grant's rows from an earlier revision are.
            got = conn.execute(f"""
                INSERT INTO pat_patents ({', '.join(PCOLS)})
                SELECT DISTINCT ON (patent_id) {', '.join(PCOLS)} FROM stage_pat_xml
                ON CONFLICT {uspto.upsert('pat_patents', ['patent_id'], PCOLS)}, loaded = now()
                WHERE pat_patents.src_product = '{PG}'
                RETURNING patent_id, xmax = 0""").fetchall()
            n["new"] += sum(1 for _, x in got if x)
            n["updated"] += sum(1 for _, x in got if not x)
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS pat_xml_done (patent_id text PRIMARY KEY) "
                         "ON COMMIT DELETE ROWS")
            with conn.cursor() as cur, cur.copy("COPY pat_xml_done FROM STDIN") as cp:
                for pid, _ in got:
                    cp.write_row((pid,))
            for table, cols, rows_, key in (("pat_assignees", ACOLS, asg, ["patent_id", "seq"]),
                                            ("pat_inventors", ICOLS, inv, ["patent_id", "seq"]),
                                            ("pat_cpc", CCOLS, cpc, ["patent_id", "subclass"])):
                _stage(conn, f"stage_{table}_xml", table, cols, rows_)
                upd = [c for c in cols if c not in ("assignee_id", "inventor_id")]   # ids set by assign_ids()
                conn.execute(f"""
                    INSERT INTO {table} ({', '.join(cols)})
                    SELECT DISTINCT ON ({', '.join(key)}) {', '.join(cols)} FROM stage_{table}_xml
                    JOIN pat_xml_done USING (patent_id)
                    ON CONFLICT {uspto.upsert(table, key, upd)} WHERE {table}.src_product = '{PG}'""")
            conn.commit()
            for x in (pats, asg, inv, cpc):
                x.clear()
        for doc in documents(path):
            r = grant(doc, src_file, src)
            if not r:
                continue
            pats.append(r[0])
            asg.extend(r[1])
            inv.extend(r[2])
            cpc.extend(r[3])
            n["grants"] += 1
            if len(pats) >= BATCH:
                go()
        go()
        uspto.record_run(conn, PG, name, n["grants"])
        conn.execute("DROP TABLE IF EXISTS stage_pat_xml, stage_pat_assignees_xml, stage_pat_inventors_xml, "
                     "stage_pat_cpc_xml")
        conn.commit()
    status(f"patents {PG} {name}: {n['grants']:,} grants, {n['new']:,} new, {n['updated']:,} updated "
           f"({time.time() - t0:.0f}s)")
    return n


def grant_files() -> list[str]:
    """Weekly files with grants after PV_TO, the newest revision of each week, oldest week first."""
    best = {}
    for f in _files(PG):
        m = re.fullmatch(r"ipgb(\d{8})_wk\d+(?:_r(\d+))?\.zip", f["fileName"])
        if m and dt.date.fromisoformat(f"{m[1][:4]}-{m[1][4:6]}-{m[1][6:]}") > PV_TO:
            rev = int(m[2] or 0)
            if m[1] not in best or rev > best[m[1]][0]:
                best[m[1]] = (rev, f["fileName"])
    return [best[k][1] for k in sorted(best)]


def load_grants(status=log) -> dict:
    tot = {"files": 0, "grants": 0, "new": 0, "updated": 0}
    names = [x for x in grant_files() if uspto.last_run(PG, x) != uspto.file_date(PG, x)]
    for k, name in enumerate(names):
        uspto.next_up(f"patents {PG} {name} (file {k + 1} of {len(names)})")
        for key, v in load_grant_file(name, status).items():
            tot[key] += v
        tot["files"] += 1
    status(f"patents {PG}: {tot}")
    return tot


def assign_ids(status=log) -> dict:
    """Borrowed PatentsView ids for this product's assignees and inventors still without one (see the docstring)."""
    t0 = time.time()
    with db.connect() as conn:
        conn.execute("SET work_mem = '256MB'")
        conn.execute("SET statement_timeout = 0")
        a = conn.execute(f"""
            UPDATE pat_assignees x SET assignee_id = m.assignee_id
            FROM (SELECT name_core, coalesce(country, '') AS country, min(assignee_id) AS assignee_id
                  FROM pat_assignees
                  WHERE src_product = 'PVGPATDIS' AND assignee_id IS NOT NULL AND name_core IN
                        (SELECT name_core FROM pat_assignees WHERE src_product = '{PG}' AND assignee_id IS NULL)
                  GROUP BY 1, 2 HAVING count(DISTINCT assignee_id) = 1) m
            WHERE x.src_product = '{PG}' AND x.assignee_id IS NULL AND x.name_core = m.name_core
              AND coalesce(x.country, '') = m.country""").rowcount
        conn.commit()
        i = conn.execute(f"""
            UPDATE pat_inventors x SET inventor_id = m.inventor_id
            FROM (SELECT xi.patent_id, xi.seq, min(pi.inventor_id) AS inventor_id
                  FROM pat_inventors xi
                  JOIN pat_assignees xa ON xa.patent_id = xi.patent_id AND xa.assignee_id IS NOT NULL
                  JOIN pat_inventors pi ON pi.name_norm = xi.name_norm AND pi.src_product = 'PVGPATDIS'
                  JOIN pat_assignees pa ON pa.patent_id = pi.patent_id AND pa.assignee_id = xa.assignee_id
                  WHERE xi.src_product = '{PG}' AND xi.inventor_id IS NULL AND xi.name_norm IS NOT NULL
                  GROUP BY 1, 2 HAVING count(DISTINCT pi.inventor_id) = 1) m
            WHERE x.patent_id = m.patent_id AND x.seq = m.seq""").rowcount
        conn.commit()
    status(f"patents {PG}: ids borrowed for {a:,} assignee rows and {i:,} inventor rows ({time.time() - t0:.0f}s)")
    return {"assignees": a, "inventors": i}


def summaries(status=log) -> dict:
    """pat_assignee_orgs and pat_inventor_people rows for the ids this product's rows carry, recomputed as
    loader/patents.summaries computes them and upserted in batches (no swap, so pages keep reading)."""
    t0 = time.time()
    out = {}
    with db.connect() as conn:
        conn.execute("SET work_mem = '128MB'")
        conn.execute("SET statement_timeout = 0")
        ids = [r[0] for r in conn.execute(
            "SELECT DISTINCT assignee_id FROM pat_assignees WHERE src_product = %s AND assignee_id IS NOT NULL",
            (PG,)).fetchall()]
        for k in range(0, len(ids), 500):
            conn.execute("""
                INSERT INTO pat_assignee_orgs (assignee_id, name, name_core, is_person, assignee_type, city, state,
                                               country, n_patents, first_grant, last_grant, n_security, src_product,
                                               src_date)
                SELECT a.assignee_id, mode() WITHIN GROUP (ORDER BY a.name), mode() WITHIN GROUP (ORDER BY a.name_core),
                       bool_and(a.is_person), mode() WITHIN GROUP (ORDER BY a.assignee_type),
                       mode() WITHIN GROUP (ORDER BY a.city), mode() WITHIN GROUP (ORDER BY a.state),
                       mode() WITHIN GROUP (ORDER BY a.country), count(DISTINCT a.patent_id), min(p.granted),
                       max(p.granted), coalesce((SELECT count(DISTINCT x.rf_id) FROM pat_assignments x
                                                 JOIN pat_assignment_docs d USING (rf_id)
                                                 JOIN pat_assignees a2 ON a2.patent_id = d.patent_id
                                                 WHERE x.is_security AND a2.assignee_id = a.assignee_id), 0),
                       mode() WITHIN GROUP (ORDER BY a.src_product), max(a.src_date)
                FROM pat_assignees a JOIN pat_patents p USING (patent_id)
                WHERE a.assignee_id = ANY(%s) GROUP BY a.assignee_id
                ON CONFLICT (assignee_id) DO UPDATE SET name = excluded.name, name_core = excluded.name_core,
                  is_person = excluded.is_person, assignee_type = excluded.assignee_type, city = excluded.city,
                  state = excluded.state, country = excluded.country, n_patents = excluded.n_patents,
                  first_grant = excluded.first_grant, last_grant = excluded.last_grant,
                  n_security = excluded.n_security, src_product = excluded.src_product,
                  src_date = excluded.src_date""", (ids[k:k + 500],))
            conn.commit()
        out["assignees"] = len(ids)
        ids = [r[0] for r in conn.execute(
            "SELECT DISTINCT inventor_id FROM pat_inventors WHERE src_product = %s AND inventor_id IS NOT NULL",
            (PG,)).fetchall()]
        for k in range(0, len(ids), BATCH):
            conn.execute("""
                INSERT INTO pat_inventor_people (inventor_id, name, name_norm, n_patents, states, places, first_grant,
                                                 last_grant, top_assignee, top_assignee_id, src_product, src_date)
                SELECT i.inventor_id, mode() WITHIN GROUP (ORDER BY concat_ws(' ', i.first_name, i.last_name)),
                       mode() WITHIN GROUP (ORDER BY i.name_norm), count(DISTINCT i.patent_id),
                       array_remove(array_agg(DISTINCT i.state), NULL),
                       left(string_agg(DISTINCT concat_ws(', ', i.city, coalesce(i.state, i.country)), '; '), 500),
                       min(p.granted), max(p.granted),
                       (SELECT a.name FROM pat_inventors i2 JOIN pat_assignees a USING (patent_id)
                        WHERE i2.inventor_id = i.inventor_id AND a.assignee_id IS NOT NULL
                        GROUP BY a.assignee_id, a.name ORDER BY count(*) DESC, a.name LIMIT 1),
                       (SELECT a.assignee_id FROM pat_inventors i2 JOIN pat_assignees a USING (patent_id)
                        WHERE i2.inventor_id = i.inventor_id AND a.assignee_id IS NOT NULL
                        GROUP BY a.assignee_id, a.name ORDER BY count(*) DESC, a.name LIMIT 1),
                       mode() WITHIN GROUP (ORDER BY i.src_product), max(i.src_date)
                FROM pat_inventors i JOIN pat_patents p USING (patent_id)
                WHERE i.inventor_id = ANY(%s) GROUP BY i.inventor_id
                ON CONFLICT (inventor_id) DO UPDATE SET name = excluded.name, name_norm = excluded.name_norm,
                  n_patents = excluded.n_patents, states = excluded.states, places = excluded.places,
                  first_grant = excluded.first_grant, last_grant = excluded.last_grant,
                  top_assignee = excluded.top_assignee, top_assignee_id = excluded.top_assignee_id,
                  src_product = excluded.src_product, src_date = excluded.src_date""", (ids[k:k + BATCH],))
            conn.commit()
        out["inventors"] = len(ids)
    status(f"patents {PG}: summaries for {out['assignees']:,} assignees and {out['inventors']:,} inventors "
           f"({time.time() - t0:.0f}s)")
    return out


# --- assignments (PASDL) -----------------------------------------------------------------------------------------

def convey_type(text: str | None) -> str | None:
    """For a conveyance text ECORSEXC never had: its groups, by the words."""
    t = (text or "").upper()
    for pat, ty in ((r"CORRECT|CONVERSION", "correct"), (r"RELEASE|TERMINATION|DISCHARGE", "release"),
                    (r"SECURITY|LIEN|PLEDGE|MORTGAGE", "security"), (r"MERGER", "merger"),
                    (r"CHANGE OF NAME|NAME CHANGE|CHANGE OF ADDRESS", "namechg"),
                    (r"CONFIRMATORY|GOVERNMENT", "govern"), (r"EMPLOY", "employee"),
                    (r"ASSIGN|TRANSFER|NUNC PRO TUNC", "assignment")):
        if re.search(pat, t):
            return ty
    return "other" if t else "missing"


def _person(name: str | None) -> bool:
    return bool(name and re.fullmatch(r"[^,]+, *[^,]+", name) and not BIZ.search(name.upper()))


def load_assign_file(name: str, status=log) -> dict:
    from loader.recalls import core
    t0 = time.time()
    path = uspto.need(PA, name)
    src = uspto.file_date(PA, name)
    acols = ["rf_id", "reel_no", "frame_no", "record_date", "convey_text", "employer_assign", "src_product",
             "src_date", "convey_type"]
    pcols = ["rf_id", "role", "seq", "name", "name_core", "exec_date", "city", "state", "country", "src_product",
             "src_date"]
    dcols = ["rf_id", "patent_id", "appno", "appno_date", "title", "src_product", "src_date"]
    n = {"read": 0, "docs": 0}
    asg, parties, docs = [], [], []
    with db.connect() as conn:
        conn.execute("SET work_mem = '128MB'")
        conn.execute("SET statement_timeout = 0")
        conn.execute("""CREATE TEMP TABLE IF NOT EXISTS stage_pat_xml_convey AS
                        SELECT convey_text, mode() WITHIN GROUP (ORDER BY convey_type) AS convey_type
                        FROM pat_assignments WHERE src_product = 'ECORSEXC' AND convey_text IS NOT NULL GROUP BY 1""")
        conn.commit()

        # Files may load in parallel streams, out of order: a daily file never replaces a later one's row.
        newer = lambda t: f" WHERE NOT ({t}.src_product = '{PA}' AND {t}.src_date > excluded.src_date)"  # noqa: E731

        def go():
            if not asg:
                return
            _stage(conn, "stage_pat_xml_asg", "pat_assignments", acols, asg)
            _stage(conn, "stage_pat_xml_parties", "pat_assignment_parties", pcols, parties)
            _stage(conn, "stage_pat_xml_docs", "pat_assignment_docs", dcols, docs)
            got = conn.execute(f"""
                INSERT INTO pat_assignment_docs ({', '.join(dcols)})
                SELECT DISTINCT ON (s.rf_id, s.patent_id) {', '.join('s.' + c for c in dcols)}
                FROM stage_pat_xml_docs s JOIN pat_patents p USING (patent_id)
                ON CONFLICT {uspto.upsert('pat_assignment_docs', ['rf_id', 'patent_id'], dcols)}{newer('pat_assignment_docs')}
                RETURNING rf_id""").fetchall()
            n["docs"] += len(got)
            keep = "s.rf_id IN (SELECT rf_id FROM stage_pat_xml_docs d JOIN pat_patents p USING (patent_id))"
            conn.execute(f"""
                INSERT INTO pat_assignments ({', '.join(acols)}, is_security)
                SELECT DISTINCT ON (s.rf_id) {', '.join('s.' + c for c in acols[:-1])},
                       coalesce(c.convey_type, s.convey_type), coalesce(c.convey_type, s.convey_type) = 'security'
                FROM stage_pat_xml_asg s LEFT JOIN stage_pat_xml_convey c USING (convey_text) WHERE {keep}
                ON CONFLICT {uspto.upsert('pat_assignments', ['rf_id'], acols + ['is_security'])}{newer('pat_assignments')}""")
            conn.execute(f"""
                INSERT INTO pat_assignment_parties ({', '.join(pcols)})
                SELECT DISTINCT ON (rf_id, role, seq) {', '.join(pcols)} FROM stage_pat_xml_parties s WHERE {keep}
                ON CONFLICT {uspto.upsert('pat_assignment_parties', ['rf_id', 'role', 'seq'], pcols)}{newer('pat_assignment_parties')}""")
            conn.commit()
            for x in (asg, parties, docs):
                x.clear()

        p = subprocess.Popen(["unzip", "-p", str(path)], stdout=subprocess.PIPE)
        try:
            for _, el in etree.iterparse(p.stdout, events=("end",), tag="patent-assignment", load_dtd=False,
                                         resolve_entities=False, huge_tree=True):
                a = el.find("assignment-record")
                reel, frame = _t(a, "reel-no"), _t(a, "frame-no")
                if reel and frame and reel.isdigit() and frame.isdigit() and _t(a, "purge-indicator") != "Y":
                    rf = int(reel) * 10000 + int(frame)
                    n["read"] += 1
                    txt = clean(_t(a, "conveyance-text"), 1000)
                    ty = convey_type(txt)
                    ors = [x for x in el.iterfind("patent-assignors/patent-assignor")]
                    emp = ty == "assignment" and "ASSIGNOR" in (txt or "").upper() and bool(ors) and \
                        all(_person(_t(x, "name")) for x in ors)
                    asg.append((rf, int(reel), int(frame), date_any(_t(a, "recorded-date/date")), txt, emp, PA, src, ty))
                    for k, x in enumerate(ors):
                        nm = clean(_t(x, "name"), 500)
                        parties.append((rf, "assignor", k, nm, core(nm)[:500] or None,
                                        date_any(_t(x, "execution-date/date")), None, None, None, PA, src))
                    for k, x in enumerate(el.iterfind("patent-assignees/patent-assignee")):
                        nm = clean(_t(x, "name"), 500)
                        parties.append((rf, "assignee", k, nm, core(nm)[:500] or None, None, clean(_t(x, "city"), 100),
                                        uspto.state_code(_t(x, "state")), clean(_t(x, "country-name"), 60), PA, src))
                    for pr in el.iterfind("patent-properties/patent-property"):
                        pid = appno = appdate = None
                        for d in pr.iterfind("document-id"):
                            kind = (_t(d, "kind") or "").upper()
                            if kind.startswith("X"):
                                appno, appdate = clean(_t(d, "doc-number"), 20), date_any(_t(d, "date"))
                            elif kind and not kind.startswith("A"):
                                pid = patent_number(_t(d, "doc-number"))
                        if pid:
                            docs.append((rf, pid, appno, appdate, clean(_t(pr, "invention-title"), 1000), PA, src))
                    if len(asg) >= BATCH:
                        go()
                el.clear()
                while el.getprevious() is not None:
                    del el.getparent()[0]
        finally:
            p.stdout.close()
            p.wait()
        go()
        uspto.record_run(conn, PA, name, n["docs"])
        conn.execute("DROP TABLE IF EXISTS stage_pat_xml_asg, stage_pat_xml_parties, stage_pat_xml_docs, "
                     "stage_pat_xml_convey")
        conn.commit()
    status(f"patent assignments {PA} {name}: {n['read']:,} recorded documents, {n['docs']:,} naming patents on FURP "
           f"({time.time() - t0:.0f}s)")
    return n


def load_assignments(status=log, shard: int = 0, shards: int = 1) -> dict:
    """Every daily assignment file not loaded yet, in date order (adYYYYMMDD.zip, from 2026-04-10); with
    shards > 1, every shards-th one from shard (parallel streams)."""
    names = sorted({f["fileName"] for f in _files(PA) if re.fullmatch(r"ad\d{8}\.zip", f["fileName"])})[shard::shards]
    tot = {"files": 0, "read": 0, "docs": 0}
    for name in names:
        if uspto.last_run(PA, name) == uspto.file_date(PA, name):
            continue
        for k, v in load_assign_file(name, status).items():
            tot[k] += v
        tot["files"] += 1
    status(f"patent assignments {PA}: {tot}")
    return tot


def run(status=log) -> dict:
    out = {"grants": load_grants(status)}
    out["ids"] = assign_ids(status)
    out["summaries"] = summaries(status)
    out["assignments"] = load_assignments(status)
    return out


def refresh(status=log) -> dict:
    """Every night (loader/uspto.py daily): new weekly grant files and daily assignment files, then ids and summaries."""
    for p in (PG, PA):
        uspto.listing(p)
        time.sleep(5)
    out = {"grants": load_grants(status)}
    if out["grants"]["files"]:
        out["ids"] = assign_ids(status)
        out["summaries"] = summaries(status)
    out["assignments"] = load_assignments(status)
    return out


if __name__ == "__main__":
    args = sys.argv[1:] or ["all"]
    uspto.start_ticker(f"patents xml {' '.join(args)}")
    if args[0] == "assignments" and len(args) > 2:
        load_assignments(shard=int(args[1]), shards=int(args[2]))
    else:
        {"grants": load_grants, "assignments": load_assignments, "ids": assign_ids, "summaries": summaries,
         "refresh": refresh, "all": run}[args[0]]()
