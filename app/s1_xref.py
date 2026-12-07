"""People and institutions named in S-1 / F-1 filings, cross-referenced with one another (owner, 2026-12-03).

Data: s1_people and s1_entities (loader/s1_people.py: Claude Haiku reads each company's latest S-1 for its
management and stockholders, and decides which same-name records are one person). Pages:
  /ipos/person/{pid}   one person: every S-1 company that names them, role, age, stake, bio, EDGAR link, other records
  /ipos/holder/{key}   one institution: every S-1 company that names it as a stockholder
and a block on each /ipos/<company> page: people (linked), institutions (linked), companies linked through them.
"""
from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from app import db, ipos

router = APIRouter()
ORDER = {"officer": 0, "director": 1, "holder": 2}
PID = re.compile(r"[a-z]+(?:-[a-z]+)*-\d{1,3}")


def _ready(conn) -> bool:
    return conn.execute("SELECT to_regclass('s1_people') AS t").fetchone()["t"] is not None


def _pid_sql() -> str:
    return "coalesce(p.pid, regexp_replace(p.name_key, '[^a-z]+', '-', 'g') || '-1')"


def person_url(pid: str) -> str:
    return f"/ipos/person/{pid}"


def holder_url(key: str) -> str:
    return "/ipos/holder/" + re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")


def _who(name: str) -> str:
    from urllib.parse import quote_plus
    return "/who?q=" + quote_plus(name)


def _co(cik: str, name: str) -> dict:
    return {"cik": cik, "name": name, "path": ipos.path(cik, name)}


def _tokens(s: str) -> set[str]:
    return {t for t in re.sub(r"[^a-z ]", " ", (s or "").lower()).split() if len(t) > 1}


def for_company(cik: str, insiders: list | None = None) -> dict | None:
    """The block for a company page: people, institutions, and the companies linked through them."""
    with db.conn() as conn:
        if not _ready(conn):
            return None
        rows = conn.execute(f"SELECT p.name, p.name_key, {_pid_sql()} AS pid, p.role, p.kind, p.age, p.bio, p.holding, p.accession "
                            "FROM s1_people p WHERE p.cik = %s ORDER BY p.id", (cik,)).fetchall()
        ents = conn.execute("SELECT name, name_key, holding FROM s1_entities WHERE cik = %s ORDER BY id", (cik,)).fetchall()
        if not rows and not ents:
            return None
        pids = sorted({r["pid"] for r in rows})
        others: dict[str, list] = {}
        if pids:
            for r in conn.execute(f"SELECT {_pid_sql()} AS pid, p.cik, co.name FROM s1_people p JOIN ipo_companies co USING (cik) "
                                  f"WHERE {_pid_sql()} = ANY(%s) AND p.cik <> %s GROUP BY 1, 2, 3 ORDER BY co.name", (pids, cik)).fetchall():
                others.setdefault(r["pid"], []).append(_co(r["cik"], r["name"]))
        keys = sorted({e["name_key"] for e in ents if e["name_key"]})
        eo: dict[str, list] = {}
        reg: dict[str, dict] = {}
        if keys:
            for r in conn.execute("SELECT e.name_key, e.cik, co.name FROM s1_entities e JOIN ipo_companies co USING (cik) "
                                  "WHERE e.name_key = ANY(%s) AND e.cik <> %s GROUP BY 1, 2, 3 ORDER BY co.name", (keys, cik)).fetchall():
                eo.setdefault(r["name_key"], []).append(_co(r["cik"], r["name"]))
            from loader.recalls import core
            cores = {e["name_key"]: core(e["name"]) for e in ents}
            for r in conn.execute("SELECT cik, name, name_core FROM ipo_companies WHERE name_core = ANY(%s) AND cik <> %s",
                                  (list({c for c in cores.values() if c}), cik)).fetchall():
                for k, c in cores.items():
                    if c == r["name_core"]:
                        reg[k] = _co(r["cik"], r["name"])
        shared = conn.execute(f"""
            WITH mine AS (SELECT DISTINCT {_pid_sql()} AS k FROM s1_people p WHERE p.cik = %s),
                 ment AS (SELECT DISTINCT name_key AS k FROM s1_entities WHERE cik = %s AND name_key <> '')
            SELECT co.cik, co.name, count(DISTINCT x.k) FILTER (WHERE x.t = 'p') AS n_people,
                   count(DISTINCT x.k) FILTER (WHERE x.t = 'e') AS n_holders,
                   (array_agg(DISTINCT x.who) FILTER (WHERE x.t = 'p'))[1:3] AS people
            FROM (SELECT 'p' AS t, {_pid_sql()} AS k, p.cik, p.name AS who FROM s1_people p
                    WHERE {_pid_sql()} IN (SELECT k FROM mine) AND p.cik <> %s
                  UNION ALL
                  SELECT 'e', e.name_key, e.cik, e.name FROM s1_entities e
                    WHERE e.name_key IN (SELECT k FROM ment) AND e.cik <> %s) x
            JOIN ipo_companies co ON co.cik = x.cik GROUP BY co.cik, co.name
            ORDER BY (count(DISTINCT x.k)) DESC, co.name LIMIT 25""", (cik, cik, cik, cik)).fetchall()
    ins = [(_tokens(i["owner_name"]), i) for i in (insiders or [])]
    people = []
    for r in sorted(rows, key=lambda r: (ORDER.get(r["kind"], 3), 0)):
        toks = set(r["name_key"].split())
        ins_hit = next((i for t, i in ins if toks and toks <= t), None)
        people.append({**r, "url": person_url(r["pid"]), "who": _who(r["name"]), "others": others.get(r["pid"], []),
                       "insider": f"/corporate/insider/{int(ins_hit['owner_cik'])}" if ins_hit else None})
    holders = [{**e, "url": holder_url(e["name_key"]), "who": _who(e["name"]), "others": eo.get(e["name_key"], []),
                "registrant": reg.get(e["name_key"])} for e in ents]
    return {"people": people, "holders": holders, "shared": shared, "accession": rows[0]["accession"] if rows else None}


def person(pid: str) -> dict | None:
    with db.conn() as conn:
        if not _ready(conn):
            return None
        rows = conn.execute(f"""SELECT p.name, p.name_key, p.role, p.kind, p.age, p.bio, p.holding, p.accession, p.year, p.cik,
                                       co.name AS company, co.state, co.sic_desc, co.priced
                                FROM s1_people p JOIN ipo_companies co USING (cik) WHERE {_pid_sql()} = %s
                                ORDER BY p.year NULLS LAST, co.name""", (pid,)).fetchall()
        if not rows:
            return None
        same = conn.execute(f"SELECT DISTINCT {_pid_sql()} AS pid FROM s1_people p WHERE p.name_key = %s AND {_pid_sql()} <> %s",
                            (rows[0]["name_key"], pid)).fetchall()
    name = max((r["name"] for r in rows), key=len)
    recs = [{**r, "path": ipos.path(r["cik"], r["company"]),
             "edgar": f"https://www.sec.gov/Archives/edgar/data/{int(r['cik'])}/{r['accession'].replace('-', '')}/"} for r in rows]
    linked = []
    seen = set()
    for r in recs:
        if r["cik"] not in seen:
            seen.add(r["cik"])
            linked.append(r)
    return {"name": name, "key": rows[0]["name_key"], "records": recs, "companies": linked, "who": _who(name),
            "others_same_name": [s["pid"] for s in same]}


def holder(key: str) -> dict | None:
    with db.conn() as conn:
        if not _ready(conn):
            return None
        rows = conn.execute("SELECT e.name, e.name_key, e.holding, e.accession, e.cik, co.name AS company, co.state, co.priced "
                            "FROM s1_entities e JOIN ipo_companies co USING (cik) "
                            "WHERE regexp_replace(lower(e.name_key), '[^a-z0-9]+', '-', 'g') = %s ORDER BY co.name", (key,)).fetchall()
        if not rows:
            return None
        from loader.recalls import core
        reg = conn.execute("SELECT cik, name FROM ipo_companies WHERE name_core = %s", (core(rows[0]["name"]),)).fetchone()
    return {"name": max((r["name"] for r in rows), key=len), "records": [{**r, "path": ipos.path(r["cik"], r["company"])} for r in rows],
            "registrant": _co(reg["cik"], reg["name"]) if reg else None, "who": _who(rows[0]["name"])}


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    from app.main import render
    return render(request, template, ipos=ipos, **ctx)


@router.get("/ipos/person/{pid}", response_class=HTMLResponse)
def person_page(request: Request, pid: str):
    ipos._gate()
    if not PID.fullmatch(pid):
        raise HTTPException(404)
    d = person(pid)
    if not d:
        raise HTTPException(404)
    return _render(request, "s1x_person.html", p=d, pid=pid)


@router.get("/ipos/holder/{key}", response_class=HTMLResponse)
def holder_page(request: Request, key: str):
    ipos._gate()
    if not re.fullmatch(r"[a-z0-9-]{2,120}", key):
        raise HTTPException(404)
    d = holder(key)
    if not d:
        raise HTTPException(404)
    return _render(request, "s1x_holder.html", h=d)
