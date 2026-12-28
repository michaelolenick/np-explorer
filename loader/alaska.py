"""Alaska's download files (Alaska Division of Corporations, Business and Professional Licensing), placed on the server by hand:

  CorporationsDownload.csv          the business registry (rows in biz_entities, read by loader/state_files.py)
  BusinessLicenseDownload.csv       every active business license
  ProfessionalLicenseDownload.csv   professional licenses: nurses, contractors, engineers, guides, pharmacies...

The state turns away programs (a bot check, not to be worked around), so once a month the files are downloaded in a browser from
https://www.commerce.alaska.gov/cbp/main/dbDownload/ and copied to /bulk/registry/ak/incoming on prod. `place` archives each one and puts it where
its loader reads it; only rows that differ are written (owner, 2026-12-27). loader/datasets.py names a file in the 8:11 report once it is five weeks old.

Licenses are linked to the Alaska registry by the owner's or the business's name: the exact name first, then the name without its legal ending,
and only when one registered business has it.

Usage: .venv/bin/python -m loader.alaska [update|place]
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import re
import shutil
import sys
from pathlib import Path

from loader import db, rawarchive
from loader.source import SourceDown

PAGE = "https://www.commerce.alaska.gov/cbp/main/dbDownload/"
ROOT = Path("/bulk/registry/ak")
INCOMING = ROOT / "incoming"
CORPORATIONS = "CorporationsDownload.csv"
LICENSES = {"business": "BusinessLicenseDownload.csv", "professional": "ProfessionalLicenseDownload.csv"}
RUN = {"business": "ak_business_licenses", "professional": "ak_professional_licenses"}
DDL = """
CREATE SCHEMA IF NOT EXISTS alaska;
CREATE TABLE IF NOT EXISTS alaska.licenses (
  kind text NOT NULL, num text NOT NULL, name text NOT NULL, name_core text, owners text[] NOT NULL DEFAULT '{}', owner_cores text[] NOT NULL DEFAULT '{}',
  is_org boolean NOT NULL, program text, type text, status text, issued date, effective date, expires date, street text, city text, state text, zip text,
  extra jsonb, entity_id text, loaded timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (kind, num));
CREATE INDEX IF NOT EXISTS ak_lic_name ON alaska.licenses (name_core text_pattern_ops);
CREATE INDEX IF NOT EXISTS ak_lic_owner ON alaska.licenses USING gin (owner_cores);
CREATE INDEX IF NOT EXISTS ak_lic_entity ON alaska.licenses (entity_id) WHERE entity_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ak_lic_program ON alaska.licenses (kind, program, type);
CREATE INDEX IF NOT EXISTS ak_lic_loaded ON alaska.licenses (loaded, kind, num);
"""
COLS = ["kind", "num", "name", "name_core", "owners", "owner_cores", "is_org", "program", "type", "status", "issued", "effective", "expires",
        "street", "city", "state", "zip", "extra", "entity_id"]
ORG = re.compile(r"\b(inc|llc|l\.l\.c|corp|corporation|company|co|ltd|limited|lp|llp|pllc|pc|trust|association|assoc|society|club|church|school|"
                 r"university|college|hospital|clinic|city of|borough|department|state of|tribe|village|council|foundation|lodge|bank|partnership|"
                 r"services?|enterprises?|group|holdings|authority|district|cooperative|center|centre|pharmacy|native|construction|associates)\b", re.I)


def _s(v) -> str | None:
    return re.sub(r"\s+", " ", v or "").strip() or None


def _d(v) -> dt.date | None:
    from loader.state_files import _date
    return _date(v)


def owners(v) -> list[str]:
    """"BRENDA  SLATS; GREGORY  SLATS;" is two people; a comma belongs to the name ("BECK, INC.")."""
    return [x for x in (_s(p) for p in (v or "").split(";")) if x]


def is_org(names) -> bool:
    return any(ORG.search(n) for n in names)


def business(r) -> dict:
    own = owners(r["Owners"])
    p = "Physical" if _s(r["PhysicalLine1"]) or _s(r["PhysicalCity"]) else "Mailing"
    return {"num": _s(r["LicenseNumber"]), "name": _s(r["BusinessName"]) or (own[0] if own else None), "owners": own, "is_org": is_org(own),
            "program": "Business License", "type": None, "status": _s(r["Status"]), "issued": _d(r["IssueDate"]), "effective": _d(r["RenewDate"]),
            "expires": _d(r["ExpireDate"]), "street": _s(f"{r[p + 'Line1']} {r[p + 'Line2']}"), "city": _s(r[p + "City"]),
            "state": _s(r[p + "State"]), "zip": _s(r[p + "Zip"]), "extra": {"telemedicine": True} if r["HasTelemedicine"] == "Yes" else None}


def professional(r) -> dict:
    own, dba = owners(r["Owners"]), _s(r["DBA"])
    return {"num": _s(r["LicenseNum"]), "name": dba or (own[0] if own else f"{_s(r['ProfType'])} {_s(r['LicenseNum'])}"), "owners": own,
            "is_org": is_org(own + ([dba] if dba else [])), "program": _s(r["Program"]), "type": _s(r["ProfType"]), "status": _s(r["Status"]),
            "issued": _d(r["DateIssued"]), "effective": _d(r["DateEffective"]), "expires": _d(r["DateExpired"]),
            "street": _s(f"{r['ADDRESS1']} {r['ADDRESS2']}"), "city": _s(r["CITY"]), "state": _s(r["STATE"]), "zip": _s(r["ZIP"]), "extra": None}


def place(status=print) -> list[str]:
    """Each file waiting in incoming/: archived, then moved to where it is read. An older file than the one in place is left alone."""
    done = []
    for name in (CORPORATIONS, *LICENSES.values()):
        src, dest = INCOMING / name, ROOT / ("ak.csv" if name == CORPORATIONS else name)
        if not src.exists():
            continue
        if dest.exists() and src.stat().st_mtime <= dest.stat().st_mtime:
            status(f"alaska: {name} in incoming is not newer than the one in place; left there")
            continue
        rawarchive.archive_file("state_files" if name == CORPORATIONS else "alaska", src, name=name, dest_name=dest.name,
                                url="https://www.commerce.alaska.gov/cbp/DBDownloads/CorporationsDownload.CSV" if name == CORPORATIONS else PAGE + "#" + name,
                                status=status)
        if dest.exists():
            shutil.copy2(dest, dest.with_name(dest.name + ".old"))
        src.replace(dest)
        status(f"alaska: {name} of {dt.date.fromtimestamp(dest.stat().st_mtime)} in place")
        done.append(name)
    return done


def _flat(n: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", (n or "").upper().replace(".", "").replace("&", " AND ")).strip()


def matcher(rows):
    """rows: (entity_id, name, name_core, entity_type) -> f(names) = the one registered business with that name, or None."""
    exact, cores = {}, {}
    for eid, name, core_, typ in rows:
        reg = typ == "Business Name Registration"            # a name on file, not a company: used only when no company has the name
        exact.setdefault(_flat(name), []).append((reg, eid))
        if core_:
            cores.setdefault(core_, []).append((reg, eid))

    def one(found):
        real = [e for reg, e in found if not reg] or [e for _, e in found]
        return real[0] if len(real) == 1 else None

    def match(names, core):
        for n in names:
            e = one(exact.get(_flat(n), []))
            if e:
                return e
        for n in names:
            c = core(n)
            if len(c) >= 4 and _flat(n) not in exact:         # the exact name is held by several: don't guess among them
                e = one(cores.get(c, []))
                if e and ORG.search(n):
                    return e
        return None
    return match


def load(kind: str, status=print) -> int:
    """One license file against its rows. Returns rows written; 0 when the file is the one already loaded."""
    from loader.business_registry import ensure_runs, note_run, run_row
    from loader.recalls import core
    p = ROOT / LICENSES[kind]
    if not p.exists():
        return 0
    day, sha = dt.date.fromtimestamp(p.stat().st_mtime).isoformat(), rawarchive.sha256_file(p)[:16]
    with db.connect() as conn:
        ensure_runs(conn)
        db.setup(conn, DDL)
        had = run_row(conn, RUN[kind]).get("mark") or "|"
        if sha == had.split("|")[1] or day < had.split("|")[0]:
            note_run(conn, RUN[kind], mark=had)
            status(f"alaska {kind} licenses: nothing new (file of {had.split('|')[0]})")
            return 0
        match = matcher(conn.execute("SELECT entity_id, name, name_core, entity_type FROM biz_entities WHERE state = 'AK' AND source = 'ak'").fetchall())
        out = {}
        with p.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                e = (business if kind == "business" else professional)(r)
                if not e["num"] or not e["name"]:
                    continue
                e.update(kind=kind, name_core=core(e["name"]) or None, owner_cores=[c for c in (core(o) for o in e["owners"]) if c],
                         entity_id=match(e["owners"] + [e["name"]], core), extra=json.dumps(e["extra"]) if e["extra"] else None)
                out[e["num"]] = tuple(e[c] for c in COLS)
        held = conn.execute("SELECT count(*) FROM alaska.licenses WHERE kind = %s", (kind,)).fetchone()[0]
        if len(out) < 0.8 * held:
            raise SourceDown(f"alaska {kind} licenses: the file has {len(out):,} rows, {held:,} are loaded; nothing changed")
        conn.execute("CREATE TEMP TABLE akl (LIKE alaska.licenses INCLUDING DEFAULTS)")
        with conn.cursor() as cur:
            db.copy_rows(cur, "akl", COLS, out.values())
        conn.execute("CREATE UNIQUE INDEX ON akl (kind, num)")
        rest = COLS[2:]
        gone = conn.execute("DELETE FROM alaska.licenses t WHERE kind = %s AND NOT EXISTS (SELECT 1 FROM akl n WHERE n.kind = t.kind AND n.num = t.num)", (kind,)).rowcount
        put = conn.execute(f"""INSERT INTO alaska.licenses AS t ({', '.join(COLS)}) SELECT {', '.join(COLS)} FROM akl
                               ON CONFLICT (kind, num) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in rest)}, loaded = now()
                               WHERE ({', '.join('t.' + c for c in rest)}) IS DISTINCT FROM ({', '.join('excluded.' + c for c in rest)})""").rowcount
        note_run(conn, RUN[kind], mark=f"{day}|{sha}", rows=len(out), wrote=put + gone, full=True)
        conn.commit()
        linked = conn.execute("SELECT count(*) FROM alaska.licenses WHERE kind = %s AND entity_id IS NOT NULL", (kind,)).fetchone()[0]
        status(f"alaska {kind} licenses: {len(out):,} in the file, {put:,} new or changed, {gone:,} gone, {linked:,} linked to registered businesses")
    return put + gone


def update(status=print) -> int:
    """The licenses. The caller places the files first (the corporations file is read by loader/state_files.py)."""
    return sum(load(k, status) for k in LICENSES)


if __name__ == "__main__":
    if (sys.argv[1:] or ["update"])[0] == "place":
        place()
    else:
        with db.only_one("business_registry"):
            from loader import state_files
            place()
            n = state_files.update("ak") + update()
        print(f"alaska: {n:,} rows written")
        sys.exit(0 if n else 9)
