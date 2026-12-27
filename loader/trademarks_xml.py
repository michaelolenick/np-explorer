"""USPTO trademarks newer than the case file dataset: the Trademark Full Text XML (no images), annual (TRTYRAP) and
daily (TRTDXFAP), into the same tm_marks and tm_owners rows loader/trademarks.py fills from TRCFECO2. Bulk files
only (loader/uspto.py lists and downloads them).

- Why (owner, 2026-10-25): TRCFECO2's newest release runs only through 2024-03-12, so marks filed or changed since
  then (VSTRAT, among others) weren't on FURP.
- What's loaded: every daily file from 2025-01-01 on (DAILY_FROM), in date order; and the 2025 annual backfile
  (ANNUAL, every case file as of 2025-12-31, in 91 files, newest serial numbers first), only the case files
  changed since the case file dataset (transaction, status or filing date on or after SINCE). The two can load
  at once (see the annual's rule below). The 2024 annual backfile is skipped: the 2025 one holds every case file
  again, a year newer.
- Same rows as TRCFECO2: mark_norm, owner_key, live and the entity and owner type labels come from
  loader/trademarks.py, name_core from loader/recalls.core. Same scope: marks filed in the last 20 years
  (uspto.CUTOFF) plus older marks still registered and live; an older mark already on FURP is updated whatever its
  status, so a mark that died since shows as dead.
- Upserts by serial number (owners by serial, entry number and party type); nothing is deleted. Dailies can load
  in parallel streams (daily K N): a daily file never replaces a row a later-released daily file wrote. A later file
  replaces an earlier one's status: the dailies in date order; the annual (as of ANNUAL_TO) replaces a row only
  when no daily file released after ANNUAL_TO wrote it; loader/trademarks.py leaves rows from these products alone.
- The XML gives only the drawing type (one digit); it's stored as TRCFECO2 stores the basic type ("4" as "4000").
- Batches of BATCH case files: COPY into unlogged staging tables, one upsert each, committed, so no long locks on
  tables pages read. Every row records its source product (TRTYRAP or TRTDXFAP) and that file's release date.
- Each loaded file is recorded in uspto_runs, so the weekly refresh (loader/uspto.py refresh) only loads new dailies.
- Owner summaries (tm_owner_orgs) for the owners these files touched are upserted in place (summaries), not rebuilt.
- Assignments: the daily assignment files (TRTDXFAG, from 2026-04-10, where TRASECO ends) into tm_assignments,
  tm_assignment_parties and tm_assignment_docs, for documents that name a mark on FURP (load_assignments).

Usage: .venv/bin/python -m loader.trademarks_xml file PRODUCT NAME | annual [K N] | daily [K N] | summaries | assignments |
       refresh | all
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
from loader.trademarks import GOODS_MAX, entity_label, is_dead, mark_norm, owner_key
from loader.uspto import clean, date_any, log

XA, XD, XG = "TRTYRAP", "TRTDXFAP", "TRTDXFAG"
PRODUCTS = (XA, XD)
ANNUAL = "apc18840407-20251231"         # the 2025 annual backfile, files -01 to -91
SINCE = dt.date(2024, 3, 1)             # TRCFECO2 runs through 2024-03-12; a margin before it
ANNUAL_TO = dt.date(2025, 12, 31)       # the annual backfile's as-of date
DAILY_FROM = dt.date(2025, 1, 1)        # the first daily file
BATCH = 5000
MCOLS = ["serial_no", "registration_no", "mark", "mark_norm", "filing_date", "registration_date", "status_code",
         "status_date", "abandon_date", "cancel_date", "renewal_date", "mark_draw_code", "live", "classes", "goods",
         "src_product", "src_date"]
OCOLS = ["serial_no", "seq", "owner_type", "name", "name_core", "owner_key", "entity", "city", "state", "country",
         "street", "org_state", "org_country", "src_product", "src_date"]


def _t(el, path: str) -> str | None:
    v = el.findtext(path)
    return v.strip() if v and v.strip() else None


def _draw(v: str | None) -> str | None:
    v = clean(v, 10)
    return f"{v}000" if v and re.fullmatch(r"\d", v) else v


def _country(v: str | None) -> str | None:
    """Address country: TRCFECO2 leaves it blank for US addresses."""
    v = clean(v, 10)
    return None if v == "US" else v


def case_files(path):
    """Each case file of a zipped XML file as (mark row, owner rows, in scope, changed since SINCE), streamed with
    unzip -p (nothing extracted to disk); each case file is dropped from the tree once read."""
    from loader.recalls import core
    p = subprocess.Popen(["unzip", "-p", str(path)], stdout=subprocess.PIPE)
    try:
        for _, el in etree.iterparse(p.stdout, events=("end",), tag="case-file", load_dtd=False,
                                     resolve_entities=False, huge_tree=True):
            sn = _t(el, "serial-number")
            if sn and sn.isdigit():
                sn = str(int(sn))
                h = el.find("case-file-header")
                g = (lambda k: _t(h, k)) if h is not None else (lambda k: None)  # noqa: E731
                fd, rd = date_any(g("filing-date")), date_any(g("registration-date"))
                ab, ca = date_any(g("abandonment-date")), date_any(g("cancellation-date"))
                sd, st = date_any(g("status-date")), clean(g("status-code"), 10)
                dead = is_dead(st, ab, ca)
                reg = (_t(el, "registration-number") or "").lstrip("0")
                cls = sorted({c.text.strip()[:10] for c in el.iterfind("classifications/classification/primary-code")
                              if c.text and c.text.strip()})
                gs = sorted((_t(s, "type-code") or "", " ".join(t.text.strip() for t in s.iterfind("text") if t.text))
                            for s in el.iterfind("case-file-statements/case-file-statement")
                            if (_t(s, "type-code") or "").startswith("GS"))
                goods = " | ".join(x[1][:GOODS_MAX] for x in gs if x[1])[:GOODS_MAX] or None
                mk = g("mark-identification")
                row = [sn, clean(reg, 20), clean(mk, 1000), (mark_norm(mk) or "")[:1000] or None, fd, rd, st, sd, ab,
                       ca, date_any(g("renewal-date")), _draw(g("mark-drawing-code")), not dead,
                       ", ".join(cls) or None, goods]
                owners = []
                for o in el.iterfind("case-file-owners/case-file-owner"):
                    nm = clean(_t(o, "party-name"), 500)
                    c = core(nm)[:500] or None
                    ost = uspto.state_code(_t(o, "state")) or None
                    seq = _t(o, "entry-number") or ""
                    owners.append([sn, int(seq) if seq.isdigit() and int(seq) < 32768 else 0,
                                   clean(_t(o, "party-type"), 10) or "", nm, c, owner_key(c, ost) if c else None,
                                   entity_label(_t(o, "legal-entity-type-code"), _t(o, "entity-statement")),
                                   clean(_t(o, "city"), 100), ost, _country(_t(o, "country")),
                                   " ".join(x for x in (clean(_t(o, "address-1"), 200), clean(_t(o, "address-2"), 200))
                                            if x) or None,
                                   uspto.state_code(_t(o, "nationality/state")), clean(_t(o, "nationality/country"), 10)])
                in_scope = bool(fd and fd >= uspto.CUTOFF) or (not dead and bool(rd))
                newest = max([d for d in (date_any(_t(el, "transaction-date")), sd, fd) if d], default=None)
                yield row, owners, in_scope, bool(newest and newest >= SINCE)
            el.clear()
            while el.getprevious() is not None:
                del el.getparent()[0]
    finally:
        p.stdout.close()
        p.wait()


def flush(conn, product: str, src: dt.date | None, marks: list, owners: list) -> tuple[int, int]:
    """One batch: staged, then upserted (inserted, updated). An out-of-scope mark only updates a row already here;
    the annual leaves rows a newer daily file wrote alone, and a 2025 daily file leaves the annual's rows alone."""
    if not marks:
        return 0, 0
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS stage_tm_xml (LIKE tm_marks INCLUDING DEFAULTS, "
                 "update_only boolean, ord int)")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS stage_tm_xml_owners (LIKE tm_owners INCLUDING DEFAULTS, ord int)")
    conn.execute("TRUNCATE stage_tm_xml, stage_tm_xml_owners")
    with conn.cursor() as cur, cur.copy(f"COPY stage_tm_xml ({', '.join(MCOLS)}, update_only, ord) FROM STDIN") as cp:
        for r in marks:
            cp.write_row(r)
    with conn.cursor() as cur, cur.copy(f"COPY stage_tm_xml_owners ({', '.join(OCOLS)}, ord) FROM STDIN") as cp:
        for r in owners:
            cp.write_row(r)
    # The annual and the 2025 dailies may load at once: whichever is newer wins (see the module docstring).
    edge = ANNUAL_TO + dt.timedelta(days=1)
    if product == XA:
        guard = f" WHERE ({{t}}.src_product <> '{XD}' OR {{t}}.src_date <= '{edge}')"
    else:
        # Dailies may load in parallel streams, out of order: a daily never replaces a later daily's row.
        guard = f" WHERE NOT ({{t}}.src_product = '{XD}' AND {{t}}.src_date > excluded.src_date)"
        if src and src <= edge:
            guard += f" AND {{t}}.src_product <> '{XA}'"
    # One staged row per key (the last one read), so an upsert never touches a row twice.
    got = conn.execute(f"""
        INSERT INTO tm_marks ({', '.join(MCOLS)})
        SELECT DISTINCT ON (serial_no) {', '.join(MCOLS)} FROM stage_tm_xml s
        WHERE NOT s.update_only OR EXISTS (SELECT 1 FROM tm_marks m WHERE m.serial_no = s.serial_no)
        ORDER BY serial_no, ord DESC
        ON CONFLICT {uspto.upsert('tm_marks', ['serial_no'], MCOLS)}, loaded = now(){guard.format(t='tm_marks')}
        RETURNING serial_no, xmax = 0""").fetchall()
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS tm_xml_done (serial_no text PRIMARY KEY) ON COMMIT DELETE ROWS")
    with conn.cursor() as cur, cur.copy("COPY tm_xml_done FROM STDIN") as cp:
        for sn, _ in got:
            cp.write_row((sn,))
    conn.execute(f"""
        INSERT INTO tm_owners ({', '.join(OCOLS)})
        SELECT DISTINCT ON (serial_no, seq, owner_type) {', '.join(OCOLS)} FROM stage_tm_xml_owners
        JOIN tm_xml_done USING (serial_no)
        ORDER BY serial_no, seq, owner_type, ord DESC
        ON CONFLICT {uspto.upsert('tm_owners', ['serial_no', 'seq', 'owner_type'], OCOLS)}{guard.format(t='tm_owners')}""")
    conn.commit()
    ins = sum(1 for _, new in got if new)
    return ins, len(got) - ins


def load_file(product: str, name: str, status=log) -> dict:
    """One XML file: download (if not here), parse, upsert in batches, record the run."""
    t0 = time.time()
    path = uspto.need(product, name)
    src = uspto.file_date(product, name)
    n = {"read": 0, "kept": 0, "inserted": 0, "updated": 0}
    marks, owners = [], []
    with db.connect() as conn:
        conn.execute("SET work_mem = '64MB'")

        def go():
            i, u = flush(conn, product, src, marks, owners)
            n["inserted"] += i
            n["updated"] += u
            marks.clear()
            owners.clear()
        for row, os_, in_scope, changed in case_files(path):
            n["read"] += 1
            if product == XA and not changed:
                continue
            k = len(marks)
            marks.append(row + [product, src, not in_scope, k])
            owners.extend(o + [product, src, k] for o in os_)
            n["kept"] += 1
            if len(marks) >= BATCH:
                go()
        go()
        uspto.record_run(conn, product, name, n["inserted"] + n["updated"])
        conn.execute("DROP TABLE IF EXISTS stage_tm_xml, stage_tm_xml_owners")
        conn.commit()
    status(f"trademarks {product} {name}: {n['read']:,} case files, {n['kept']:,} kept, {n['inserted']:,} new, "
           f"{n['updated']:,} updated ({time.time() - t0:.0f}s)")
    return n


def _files(product: str) -> list[dict]:
    d = json.loads((uspto.DATA / f"product_{product}.json").read_text())
    return d["bulkDataProductBag"][0]["productFileBag"]["fileDataBag"]


def todo(product: str) -> list[str]:
    """Files not loaded yet with their current release, in order: the annual's parts (newest serial numbers
    first), or the dailies from DAILY_FROM on (apcYYMMDD.zip, by date)."""
    if product == XA:
        names = sorted({f["fileName"] for f in _files(XA) if f["fileName"].startswith(ANNUAL + "-")}, reverse=True)
    else:
        names = sorted({f["fileName"] for f in _files(XD) if re.fullmatch(r"apc\d{6}\.zip", f["fileName"])
                        and dt.date(2000 + int(f["fileName"][3:5]), int(f["fileName"][5:7]),
                                    int(f["fileName"][7:9])) >= DAILY_FROM})
    return [x for x in names if uspto.last_run(product, x) != uspto.file_date(product, x)]


def load(product: str, status=log, shard: int = 0, shards: int = 1) -> dict:
    """The files not loaded yet; with shards > 1, every shards-th one from shard (parallel streams)."""
    tot = {"files": 0, "read": 0, "kept": 0, "inserted": 0, "updated": 0}
    names = todo(product)[shard::shards]
    for k, name in enumerate(names):
        uspto.next_up(f"trademarks {product} {name} (file {k + 1} of {len(names)})")
        for key, v in load_file(product, name, status).items():
            tot[key] += v
        tot["files"] += 1
    status(f"trademarks {product}: {tot}")
    return tot


def summaries(since: dt.datetime | None = None, status=log) -> int:
    """tm_owner_orgs rows for the owners of marks these products loaded (since a time, or all of them), recomputed
    from tm_owners and upserted in batches of owner keys: no rebuild and swap, so owner pages and search keep
    reading."""
    t0 = time.time()
    with db.connect() as conn:
        conn.execute("SET work_mem = '128MB'")
        keys = [r[0] for r in conn.execute(
            "SELECT DISTINCT o.owner_key FROM tm_owners o JOIN tm_marks m USING (serial_no) "
            "WHERE o.owner_key IS NOT NULL AND o.src_product = ANY(%s)" + (" AND m.loaded >= %s" if since else ""),
            (list(PRODUCTS),) + ((since,) if since else ())).fetchall()]
        for i in range(0, len(keys), BATCH):
            conn.execute("""
                INSERT INTO tm_owner_orgs (owner_key, name, name_core, state, country, entity, n_marks, n_live,
                                           first_filed, last_filed, src_product, src_date)
                SELECT o.owner_key, mode() WITHIN GROUP (ORDER BY o.name), min(o.name_core), min(o.state),
                       mode() WITHIN GROUP (ORDER BY o.country), mode() WITHIN GROUP (ORDER BY o.entity),
                       count(DISTINCT o.serial_no), count(DISTINCT o.serial_no) FILTER (WHERE m.live),
                       min(m.filing_date), max(m.filing_date), mode() WITHIN GROUP (ORDER BY o.src_product DESC),
                       max(o.src_date)
                FROM tm_owners o JOIN tm_marks m USING (serial_no)
                WHERE o.owner_key = ANY(%s) GROUP BY o.owner_key
                ON CONFLICT (owner_key) DO UPDATE SET name = excluded.name, name_core = excluded.name_core,
                  state = excluded.state, country = excluded.country, entity = excluded.entity,
                  n_marks = excluded.n_marks, n_live = excluded.n_live, first_filed = excluded.first_filed,
                  last_filed = excluded.last_filed, src_product = excluded.src_product, src_date = excluded.src_date""",
                         (keys[i:i + BATCH],))
            conn.commit()
    status(f"trademarks: {len(keys):,} owner summaries from the XML files ({time.time() - t0:.0f}s)")
    return len(keys)


# --- assignments (TRTDXFAG) --------------------------------------------------------------------------------------

def convey_type(text: str | None) -> str | None:
    """For a conveyance text the yearly dataset (TRASECO) never had: its groups, by the words."""
    t = (text or "").upper()
    for pat, ty in ((r"CORRECT", "correction"), (r"RELEASE|TERMINATION|DISCHARGE", "release"),
                    (r"SECURITY|LIEN|PLEDGE|MORTGAGE", "security interest"), (r"MERGER", "merger"),
                    (r"CHANGE OF NAME|NAME CHANGE|CONVERSION|CHANGE OF ADDRESS", "name change"),
                    (r"ASSIGN|TRANSFER|NUNC PRO TUNC", "assignment")):
        if re.search(pat, t):
            return ty
    return "other" if t else None


def load_assign_file(name: str, status=log) -> dict:
    """One daily assignment file: the recorded documents naming a mark on FURP (tm_assignment_docs joined to
    tm_marks), with the assignment (rf_id = reel * 10000 + frame, as TRASECO numbers them) and its assignors and
    assignees. The type is the one TRASECO gave the same conveyance text, else convey_type()."""
    from loader.recalls import core
    t0 = time.time()
    path = uspto.need(XG, name)
    src = uspto.file_date(XG, name)
    acols = ["rf_id", "reel_no", "frame_no", "record_date", "convey_text", "src_product", "src_date"]
    pcols = ["rf_id", "role", "seq", "name", "name_core", "exec_date", "city", "state", "country", "entity",
             "src_product", "src_date"]
    dcols = ["rf_id", "serial_no", "registration_no", "src_product", "src_date"]
    n = {"read": 0, "docs": 0}
    asg, parties, docs = [], [], []
    with db.connect() as conn:
        conn.execute("SET work_mem = '64MB'")
        conn.execute("""CREATE TEMP TABLE IF NOT EXISTS stage_tm_xml_convey AS
                        SELECT convey_text, mode() WITHIN GROUP (ORDER BY convey_type) AS convey_type
                        FROM tm_assignments WHERE src_product = 'TRASECO' AND convey_text IS NOT NULL GROUP BY 1""")
        conn.commit()

        def go():
            if not asg:
                return
            for t, like in (("stage_tm_xml_asg", "tm_assignments"), ("stage_tm_xml_parties", "tm_assignment_parties"),
                            ("stage_tm_xml_docs", "tm_assignment_docs")):
                conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {t} (LIKE {like} INCLUDING DEFAULTS)")
                conn.execute(f"TRUNCATE {t}")
            for t, cols, rows_ in (("stage_tm_xml_asg", acols + ["convey_type"], asg),
                                   ("stage_tm_xml_parties", pcols, parties), ("stage_tm_xml_docs", dcols, docs)):
                with conn.cursor() as cur, cur.copy(f"COPY {t} ({', '.join(cols)}) FROM STDIN") as cp:
                    for r in rows_:
                        cp.write_row(r)
            got = conn.execute(f"""
                INSERT INTO tm_assignment_docs ({', '.join(dcols)})
                SELECT DISTINCT ON (s.rf_id, s.serial_no) {', '.join('s.' + c for c in dcols)}
                FROM stage_tm_xml_docs s JOIN tm_marks m USING (serial_no)
                ON CONFLICT {uspto.upsert('tm_assignment_docs', ['rf_id', 'serial_no'], dcols)}
                RETURNING rf_id""").fetchall()
            n["docs"] += len(got)
            conn.execute(f"""
                INSERT INTO tm_assignments ({', '.join(acols)}, convey_type)
                SELECT DISTINCT ON (s.rf_id) {', '.join('s.' + c for c in acols)}, coalesce(c.convey_type, s.convey_type)
                FROM stage_tm_xml_asg s LEFT JOIN stage_tm_xml_convey c USING (convey_text)
                WHERE s.rf_id IN (SELECT rf_id FROM stage_tm_xml_docs s2 JOIN tm_marks m USING (serial_no))
                ON CONFLICT {uspto.upsert('tm_assignments', ['rf_id'], acols + ['convey_type'])}""")
            conn.execute(f"""
                INSERT INTO tm_assignment_parties ({', '.join(pcols)})
                SELECT DISTINCT ON (rf_id, role, seq) {', '.join(pcols)} FROM stage_tm_xml_parties
                WHERE rf_id IN (SELECT rf_id FROM stage_tm_xml_docs s2 JOIN tm_marks m USING (serial_no))
                ON CONFLICT {uspto.upsert('tm_assignment_parties', ['rf_id', 'role', 'seq'], pcols)}""")
            conn.commit()
            asg.clear()
            parties.clear()
            docs.clear()

        p = subprocess.Popen(["unzip", "-p", str(path)], stdout=subprocess.PIPE)
        try:
            for _, el in etree.iterparse(p.stdout, events=("end",), tag="assignment-entry", load_dtd=False,
                                         resolve_entities=False, huge_tree=True):
                a = el.find("assignment")
                reel, frame = _t(a, "reel-no") if a is not None else None, _t(a, "frame-no") if a is not None else None
                if reel and frame and reel.isdigit() and frame.isdigit() and _t(a, "purge-indicator") != "Y":
                    rf = str(int(reel) * 10000 + int(frame))
                    n["read"] += 1
                    txt = clean(_t(a, "conveyance-text"), 1000)
                    asg.append((rf, int(reel), int(frame), date_any(_t(a, "date-recorded")), txt, XG, src,
                                convey_type(txt)))
                    for role, tag in (("assignor", "assignors/assignor"), ("assignee", "assignees/assignee")):
                        for k, x in enumerate(el.iterfind(tag)):
                            nm = clean(_t(x, "person-or-organization-name"), 500)
                            parties.append((rf, role, k, nm, core(nm)[:500] or None, date_any(_t(x, "execution-date")),
                                            clean(_t(x, "city"), 100), uspto.state_code(_t(x, "state")),
                                            clean(_t(x, "country-name"), 60), clean(_t(x, "legal-entity-text"), 100),
                                            XG, src))
                    for pr in el.iterfind("properties/property"):
                        sn = _t(pr, "serial-no")
                        if sn and sn.isdigit():
                            docs.append((rf, str(int(sn)), clean((_t(pr, "registration-no") or "").lstrip("0"), 20),
                                         XG, src))
                    if len(asg) >= BATCH:
                        go()
                el.clear()
                while el.getprevious() is not None:
                    del el.getparent()[0]
        finally:
            p.stdout.close()
            p.wait()
        go()
        uspto.record_run(conn, XG, name, n["docs"])
        conn.execute("DROP TABLE IF EXISTS stage_tm_xml_asg, stage_tm_xml_parties, stage_tm_xml_docs, "
                     "stage_tm_xml_convey")
        conn.commit()
    status(f"trademark assignments {XG} {name}: {n['read']:,} recorded documents, {n['docs']:,} naming marks on FURP "
           f"({time.time() - t0:.0f}s)")
    return n


def load_assignments(status=log) -> dict:
    """Every daily assignment file not loaded yet, in date order (asbYYMMDD.zip, from 2026-04-10)."""
    names = sorted({f["fileName"] for f in _files(XG) if re.fullmatch(r"asb\d{6}\.zip", f["fileName"])})
    tot = {"files": 0, "read": 0, "docs": 0}
    for name in names:
        if uspto.last_run(XG, name) == uspto.file_date(XG, name):
            continue
        for k, v in load_assign_file(name, status).items():
            tot[k] += v
        tot["files"] += 1
    status(f"trademark assignments {XG}: {tot}")
    return tot


def refresh(status=log) -> dict:
    """Every night (loader/uspto.py daily): the new daily case files and assignment files, then the summaries of
    the owners they touched."""
    t0 = dt.datetime.now(dt.timezone.utc)
    for p in (XD, XG):
        uspto.listing(p)
        time.sleep(5)
    out = {"marks": load(XD, status), "assignments": load_assignments(status)}
    if out["marks"]["files"]:
        summaries(since=t0, status=status)
    return out


def run(status=log) -> None:
    load(XA, status)
    load(XD, status)
    summaries(status=status)
    load_assignments(status)


if __name__ == "__main__":
    args = sys.argv[1:] or ["all"]
    uspto.start_ticker(f"trademarks xml {' '.join(args)}")
    if args[0] == "file":
        load_file(args[1], args[2])
    elif args[0] in ("annual", "daily"):
        load(XA if args[0] == "annual" else XD, shard=int(args[1]) if len(args) > 2 else 0,
             shards=int(args[2]) if len(args) > 2 else 1)
    else:
        {"summaries": summaries, "assignments": load_assignments, "refresh": refresh, "all": run}[args[0]]()
