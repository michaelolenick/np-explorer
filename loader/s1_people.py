"""People and institutions named in S-1 / F-1 filings, read by Claude Haiku (owner, 2026-12-03: "cross ref people in
the s1 filings and companies with one another, use anthropic keys, haiku is fine, link them with hyperlinks").

For each company in ipo_companies we take its latest S-1, S-1/A, F-1 or F-1/A, cut out the Management and the
Principal/Selling Stockholders sections, and ask Haiku for the people (officers, directors, holders: name, role, age,
short bio, holding) and the institutions that hold stock. Rows go to s1_people and s1_entities; s1_people_done says what
was read. The key is CATEGORIZE_API_KEY, else ANTHROPIC_API_KEY (loader.ntee.anthropic_headers); never printed.

  python -m loader.s1_people run [--limit N] [--workers 3] [--cik 123 ...]   read filings not yet done
  python -m loader.s1_people status                                          counts and spend
  python -m loader.s1_people match [--limit N]                               decide which same-name records are one person (Haiku)
  python -m loader.s1_people show CIK                                        what was found for one company
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx

from loader import db, ntee, s1_terms

MODEL = os.environ.get("S1P_MODEL", "claude-haiku-5-5")
HARD_STOP = float(os.environ.get("S1P_HARD_STOP", "60"))
FORMS = ("S-1", "S-1/A", "F-1", "F-1/A")
SEC_CHARS = 12000

SYSTEM = """You read two excerpts from an SEC registration statement (S-1 or F-1): the Management section and the
Principal (and Selling) Stockholders section. Return everyone named as a person and every institution named as a
stockholder. Rules:
- people: one entry per individual. role is the title or relationship exactly as written ("Chief Executive Officer and
  Director", "Director", "5% holder", "Selling stockholder"). kind is officer, director or holder (use officer or director
  when they are one, even if they also hold stock). age is the number as text, or "". bio is at most 200 characters:
  the employers and positions the filing gives for the person, nothing else. holding is the stake as written (percent
  or shares), or "".
- entities: companies, funds and trusts named as stockholders, with holding as written. Do not list a fund's partners.
- Use only what the excerpts say. Spell names as written, without titles (Dr., Mr.). Skip "all directors and executive
  officers as a group". If an excerpt is missing or has no names, return empty lists."""

SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["people", "entities"],
    "properties": {
        "people": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "role", "kind", "age", "bio", "holding"],
            "properties": {"name": {"type": "string"}, "role": {"type": "string"},
                           "kind": {"type": "string", "enum": ["officer", "director", "holder"]},
                           "age": {"type": "string"}, "bio": {"type": "string"}, "holding": {"type": "string"}}}},
        "entities": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "holding"],
            "properties": {"name": {"type": "string"}, "holding": {"type": "string"}}}},
    },
}

DDL = [
    """CREATE TABLE IF NOT EXISTS s1_people (
        id bigserial PRIMARY KEY, cik text NOT NULL, accession text NOT NULL, name text NOT NULL, name_key text NOT NULL,
        role text, kind text, age text, bio text, holding text, model text, loaded timestamptz NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS s1_people_key ON s1_people (name_key)",
    "CREATE INDEX IF NOT EXISTS s1_people_cik ON s1_people (cik)",
    """CREATE TABLE IF NOT EXISTS s1_entities (
        id bigserial PRIMARY KEY, cik text NOT NULL, accession text NOT NULL, name text NOT NULL, name_key text NOT NULL,
        holding text, model text, loaded timestamptz NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS s1_entities_key ON s1_entities (name_key)",
    "CREATE INDEX IF NOT EXISTS s1_entities_cik ON s1_entities (cik)",
    """CREATE TABLE IF NOT EXISTS s1_people_done (
        cik text PRIMARY KEY, accession text NOT NULL, status text NOT NULL, note text, chars int, people int, entities int,
        cost numeric(10,5) NOT NULL DEFAULT 0, at timestamptz NOT NULL DEFAULT now())""",
]

_lock = threading.Lock()
_spent = 0.0


def person_key(name: str) -> str:
    """first + last, lowercase ASCII, no titles, suffixes or middle names: 'Dr. John Q. Smith, Jr.' -> 'john smith'."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(?:dr|mr|mrs|ms|prof|sir|hon)\b\.?", " ", s)
    s = re.sub(r"\b(?:jr|sr|ii|iii|iv|md|m\.d|ph\.?d|esq|cpa|mba|cfa)\b\.?", " ", s)
    parts = [p for p in re.sub(r"[^a-z' -]+", " ", s).replace("-", " ").split() if len(p) > 1 or False]
    return f"{parts[0]} {parts[-1]}" if len(parts) >= 2 else ""


def entity_key(name: str) -> str:
    return s1_terms.name_key(name or "")


MGMT = re.compile(r"(?:executive officers and directors|directors and executive officers|our management|"
                  r"management and board of directors|board of directors and executive officers)", re.I)
PRIN = re.compile(r"(?:principal (?:and selling )?(?:stock|share)holders|selling (?:stock|share)holders|"
                  r"security ownership of (?:certain )?beneficial|beneficial ownership of)", re.I)
AGE = re.compile(r"\b(?:[3-7]\d)\b")
PCT = re.compile(r"\d(?:\.\d)?\s*%|\b\d{1,3},\d{3},\d{3}\b")


def _best(flat: str, head: re.Pattern, score) -> str:
    """The stretch of text after the heading occurrence that looks most like the real section (the table of
    contents entry has no ages or percentages after it)."""
    best, best_n = "", 0
    for m in head.finditer(flat):
        seg = flat[m.start():m.start() + SEC_CHARS]
        n = score(seg[:6000])
        if n > best_n:
            best, best_n = seg, n
    return best if best_n >= 3 else ""


def sections(html: str) -> tuple[str, str]:
    flat = re.sub(r"[ \t\r\f\v]+", " ", s1_terms.strip_html(html))
    flat = re.sub(r"\n\s*\n+", "\n", flat)
    return (_best(flat, MGMT, lambda t: len(AGE.findall(t))), _best(flat, PRIN, lambda t: len(PCT.findall(t))))


def pick_filings(conn, ciks=None, limit=None):
    q = """SELECT DISTINCT ON (f.cik) f.cik, f.accession, f.form, f.company_name
           FROM ipo_filings f WHERE f.form = ANY(%s)
             AND NOT EXISTS (SELECT 1 FROM s1_people_done d WHERE d.cik = f.cik)"""
    args = [list(FORMS)]
    if ciks:
        q += " AND f.cik = ANY(%s)"
        args.append([str(int(c)) for c in ciks])
    q += " ORDER BY f.cik, f.filed DESC, f.accession DESC"
    rows = conn.execute(q, args).fetchall()
    return rows[:limit] if limit else rows


def ask(mgmt: str, prin: str):
    user = f"MANAGEMENT SECTION:\n{mgmt or '(not found)'}\n\nPRINCIPAL STOCKHOLDERS SECTION:\n{prin or '(not found)'}"
    return ntee._post_anthropic(SYSTEM, user, 6000, SCHEMA, MODEL)


def process(job) -> dict:
    global _spent
    cik, acc, form, name = job
    with _lock:
        if _spent >= HARD_STOP:
            return {"cik": cik, "status": "stopped"}
    url, html, note = s1_terms.primary_document(cik, acc, form)
    if not html:
        return {"cik": cik, "acc": acc, "status": "no document", "note": note}
    mgmt, prin = sections(html)
    if not mgmt and not prin:
        return {"cik": cik, "acc": acc, "status": "no sections", "chars": len(html)}
    out, usage, err = ask(mgmt, prin)
    cost = float(usage.get("cost") or 0)
    with _lock:
        _spent += cost
    if out is None:
        return {"cik": cik, "acc": acc, "status": "error", "note": err, "cost": cost}
    return {"cik": cik, "acc": acc, "status": "ok", "people": out.get("people") or [], "entities": out.get("entities") or [],
            "cost": cost, "chars": len(mgmt) + len(prin)}


def write(conn, r: dict) -> None:
    ppl, ents = r.get("people") or [], r.get("entities") or []
    if r["status"] == "stopped":
        return
    cik, acc = r["cik"], r.get("acc") or ""
    if r["status"] == "ok":
        conn.execute("DELETE FROM s1_people WHERE cik = %s", (cik,))
        conn.execute("DELETE FROM s1_entities WHERE cik = %s", (cik,))
        seen = set()
        for p in ppl:
            nm = (p.get("name") or "").strip()
            k = person_key(nm)
            if not nm or (k, p.get("role")) in seen:
                continue
            seen.add((k, p.get("role")))
            conn.execute("INSERT INTO s1_people (cik, accession, name, name_key, role, kind, age, bio, holding, model) "
                         "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                         (cik, acc, nm[:120], k, (p.get("role") or "")[:200], p.get("kind"), (p.get("age") or "")[:6],
                          (p.get("bio") or "")[:300], (p.get("holding") or "")[:80], MODEL))
        for e in ents:
            nm = (e.get("name") or "").strip()
            if nm:
                conn.execute("INSERT INTO s1_entities (cik, accession, name, name_key, holding, model) VALUES (%s,%s,%s,%s,%s,%s)",
                             (cik, acc, nm[:160], entity_key(nm), (e.get("holding") or "")[:80], MODEL))
    conn.execute("INSERT INTO s1_people_done (cik, accession, status, note, chars, people, entities, cost) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (cik) DO UPDATE SET accession = EXCLUDED.accession, "
                 "status = EXCLUDED.status, note = EXCLUDED.note, chars = EXCLUDED.chars, people = EXCLUDED.people, "
                 "entities = EXCLUDED.entities, cost = EXCLUDED.cost, at = now()",
                 (cik, acc, r["status"], (r.get("note") or "")[:200], r.get("chars"), len(ppl), len(ents), r.get("cost") or 0))


def run(limit=None, workers=3, ciks=None) -> None:
    global _spent
    with db.connect() as conn:
        for s in DDL:
            conn.execute(s)
        conn.commit()
        _spent = float(conn.execute("SELECT coalesce(sum(cost),0) FROM s1_people_done").fetchone()[0])
        jobs = pick_filings(conn, ciks, limit)
    print(f"s1_people: {len(jobs)} companies to read; spent so far ${_spent:.2f}; stop at ${HARD_STOP:.0f}", flush=True)
    done = 0
    with db.connect() as conn, ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(process, (j[0], j[1], j[2], j[3])): j for j in jobs}
        for f in as_completed(futs):
            try:
                r = f.result()
            except Exception as e:  # noqa: BLE001
                j = futs[f]
                r = {"cik": j[0], "acc": j[1], "status": "error", "note": type(e).__name__}
            write(conn, r)
            conn.commit()
            done += 1
            if done % 50 == 0 or done <= 5:
                print(f"  {done}/{len(jobs)} {r['status']} people={len(r.get('people') or [])} spent ${_spent:.2f}", flush=True)
            if r["status"] == "stopped":
                print("hard stop reached", flush=True)
                break


# --- same name, same person? (Haiku decides which S-1 records are one individual) -------------------------------
MATCH_SYSTEM = """You get records of people with the same name from different SEC registration statements (S-1 or F-1):
id, company, state, industry, filing year, role, age at filing, bio. Decide which records are the same individual.
Same person: roles, employers and industries fit one career, and ages agree once the years between the filings are
added (a person aged 45 in 2005 is about 55 in 2015). Different people: the ages or careers clearly cannot fit, or the
bios name different people. When unsure, keep them apart. Return groups of ids; every id appears in exactly one group."""
MATCH_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["groups"], "properties": {"groups": {
    "type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["ids"],
                               "properties": {"ids": {"type": "array", "items": {"type": "integer"}}}}}}}
MATCH_ADD = ["ALTER TABLE s1_people ADD COLUMN IF NOT EXISTS pid text", "ALTER TABLE s1_people ADD COLUMN IF NOT EXISTS year int",
             "CREATE INDEX IF NOT EXISTS s1_people_pid ON s1_people (pid)",
             """CREATE TABLE IF NOT EXISTS s1_person_match (name_key text PRIMARY KEY, n_records int, n_people int,
                status text, cost numeric(10,5) NOT NULL DEFAULT 0, at timestamptz NOT NULL DEFAULT now())"""]


def pid_of(key: str, n: int) -> str:
    return re.sub(r"[^a-z]+", "-", key).strip("-") + f"-{n}"


def match(limit=None, workers=4) -> None:
    """One pid per individual: names that appear in two or more companies go to Haiku; the rest are one person each."""
    with db.connect() as conn:
        for q in DDL + MATCH_ADD:
            conn.execute(q)
        conn.execute("UPDATE s1_people p SET year = extract(year FROM (SELECT max(f.filed) FROM ipo_filings f "
                     "WHERE f.accession = p.accession))::int WHERE year IS NULL")
        conn.execute("UPDATE s1_people SET pid = regexp_replace(name_key, '[^a-z]+', '-', 'g') || '-1' "
                     "WHERE pid IS NULL AND name_key <> '' AND name_key NOT IN "
                     "(SELECT name_key FROM s1_people WHERE name_key <> '' GROUP BY 1 HAVING count(DISTINCT cik) > 1)")
        conn.commit()
        keys = [r[0] for r in conn.execute(
            "SELECT name_key FROM s1_people WHERE name_key <> '' AND name_key NOT IN (SELECT name_key FROM s1_person_match) "
            "GROUP BY 1 HAVING count(DISTINCT cik) > 1 ORDER BY count(*) DESC").fetchall()]
    keys = keys[:limit] if limit else keys
    print(f"s1_people match: {len(keys)} names to decide", flush=True)

    def one(key):
        with db.connect() as c:
            rows = c.execute("SELECT p.id, co.name AS company, co.state, co.sic_desc, p.year, p.role, p.age, p.bio FROM s1_people p "
                             "JOIN ipo_companies co USING (cik) WHERE p.name_key = %s ORDER BY p.id LIMIT 40", (key,)).fetchall()
        user = "\n".join(f"id={r[0]} | {r[1]} | {r[2] or ''} | {r[3] or ''} | filed {r[4]} | {r[5]} | age {r[6] or '?'} | {r[7] or ''}"[:420]
                         for r in rows)
        out, usage, err = ntee._post_anthropic(MATCH_SYSTEM, f"Name: {key}\n{user}", 2000, MATCH_SCHEMA, MODEL)
        return key, [r[0] for r in rows], out, float(usage.get("cost") or 0), err

    done = 0
    with db.connect() as conn, ThreadPoolExecutor(workers) as ex:
        for f in as_completed([ex.submit(one, k) for k in keys]):
            key, ids, out, cost, err = f.result()
            groups = [g["ids"] for g in (out or {}).get("groups", [])] if out else []
            seen = {i for g in groups for i in g}
            groups = [[i for i in g if i in ids] for g in groups]
            groups = [g for g in groups if g] + [[i] for i in ids if i not in seen]
            if out is None:
                groups = [ids]                      # model failed: leave them as one name, flagged by status
            for n, g in enumerate(groups, 1):
                conn.execute("UPDATE s1_people SET pid = %s WHERE id = ANY(%s)", (pid_of(key, n), g))
            conn.execute("INSERT INTO s1_person_match (name_key, n_records, n_people, status, cost) VALUES (%s,%s,%s,%s,%s) "
                         "ON CONFLICT (name_key) DO NOTHING", (key, len(ids), len(groups), "ok" if out else f"error {err}", cost))
            conn.commit()
            done += 1
            if done % 200 == 0:
                print(f"  {done}/{len(keys)}", flush=True)


def status() -> None:
    with db.connect() as conn:
        print(conn.execute("SELECT status, count(*), coalesce(sum(people),0), coalesce(sum(entities),0), coalesce(sum(cost),0) "
                           "FROM s1_people_done GROUP BY 1 ORDER BY 2 DESC").fetchall())


def show(cik: str) -> None:
    with db.connect() as conn:
        for r in conn.execute("SELECT name, role, kind, age, holding, bio FROM s1_people WHERE cik = %s ORDER BY id", (str(int(cik)),)):
            print(r)
        for r in conn.execute("SELECT name, holding FROM s1_entities WHERE cik = %s ORDER BY id", (str(int(cik)),)):
            print("ENTITY", r)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status", "show", "match"])
    ap.add_argument("arg", nargs="*")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=3)
    a = ap.parse_args()
    if a.cmd == "run":
        run(a.limit, a.workers, a.arg or None)
    elif a.cmd == "match":
        match(a.limit, a.workers)
    elif a.cmd == "status":
        status()
    else:
        show(a.arg[0])
