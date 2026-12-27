"""Vessels and companies named in MAIB investigation reports, read from the report's own "Vessel details" / "Ship particulars"
table by rules (no LLM, no cost). Writes maib.entities rows with model = 'rules'; the Claude Haiku pass
(loader.maib_reports extract) replaces a report's rows if it is ever run (it deletes by link first).

Run: python -m loader.maib_rules run      (rebuild the rule rows)   |   python -m loader.maib_rules status
Then: python -m loader.maib_reports match (xlinks to FURP records) and python -m loader.maib_rules ukmatch (Companies House).
"""
from __future__ import annotations

import re
import sys

from loader import db

MODEL = "rules"
_SEP = r"(?:[ \t]*:[ \t]*|[ \t]{2,})"
_LINE = re.compile(r"^[ \t]*(?P<label>[A-Za-z][A-Za-z’'()&/, .-]{2,60}?)" + _SEP + r"(?P<val>\S.*?)[ \t]*$", re.M)
_OWNER = re.compile(r"^(?:registered )?owners?(?: ?& ?(?:(?:technical |ship )?managers?)?)?$|^owners? and (?:technical |ship )?managers?$", re.I)
_MANAGER = re.compile(r"^(?:(?:technical|ship|vessel|commercial|crew) )?managers?(?:\(s\))?$|^managers?$|^management company$", re.I)
_OPERATOR = re.compile(r"^(?:vessel )?operators?$|^operating company$", re.I)
_VNAME = re.compile(r"^(?:vessel['’]?s name|name of vessel|vessel name|ship['’]?s name)$", re.I)
_NOT = re.compile(r"^(?:as above|as owner|as per .*|same as .*|see .*|as owners?|ditto|n/?a|not applicable|unknown|none|private|various|see below|-+|nil|owner|the owner|master)$", re.I)
_PERSON = re.compile(r"^(?:mr|mrs|ms|miss|dr|captain|capt)\b\.?", re.I)
_LEGAL = re.compile(r"\b(?:ltd|limited|plc|llc|inc|gmbh|ab|as|a/s|bv|b\.v\.|sa|s\.a\.|nv|co|company|shipping|marine|lines|line|fisheries|fishing|"
                    r"trawlers|council|authority|harbour|port|ferries|ferry|services|group|holdings|partnership|llp|ship management|"
                    r"management|offshore|tankers|navigation|maritime|trust|corporation|corp|kg|oy|ltda|denizcilik|rederi|reederei|rederij|armement|naviera|"
                    r"trading|enterprises|industries|energy|fleet|boats|charters?|yachts?|sailing|cruises?|cruise|dredging|towage|tugs?|towing|salvage|"
                    r"lifeboat|institution|club|school|college|university|agency|board|ministry|department|commissioners|constabulary|"
                    r"cooperative|co-operative|association|society|foundation|charity|yard|yards|shipyard|shipbuilders|engineering|logistics|transport)\b", re.I)


_SUFFIX = r"(?:ltd\.?|limited|plc|llp|llc|gmbh|b\.v\.|bv|a/s|s\.a\.|inc\.?|ltda)"


def _company(val: str) -> str | None:
    v = re.sub(r"\s+", " ", val.replace("’", "'")).strip(" .;:-")
    if not v or _NOT.match(v) or _PERSON.match(v):
        return None
    v = re.sub(r"\b(.{4,}?)\s+\1\b", r"\1", v, flags=re.I)                    # two-column PDF text doubles a cell: "X X"
    if re.match(r"^(?:privately owned|not applicable|n/a)\b", v, re.I):
        return None
    v = re.sub(r"\s+(?:privately owned|not applicable)\b.*$", "", v, flags=re.I)
    m = re.match(r"^(.*?\b" + _SUFFIX + r"(?:\s+" + _SUFFIX + r")*)(?=\s|$)", v, re.I)  # text after the legal form is the next cell
    if m and m.group(1).strip():
        v = m.group(1)
    v = re.split(r"\s*(?:;|\(|\[| – | - )\s*", v)[0]
    v = v.split(",")[0].strip(" .")
    if len(v) < 4 or not re.search(r"[A-Za-z]{3}", v) or len(v) > 90:
        return None
    # a bare personal name ("J Smith") has no legal or trade word: skip unless it carries one
    if not _LEGAL.search(v) and len(v.split()) <= 3 and not re.search(r"\d", v):
        return None
    return v


def parse(title: str, text: str) -> dict:
    """{'vessels': [{name, imo, flag, type}], 'companies': [{name, role}]} from the first particulars table."""
    out = {"vessels": [], "companies": []}
    m = re.search(r"registered owner|ship particulars|vessel details|vessel particulars|particulars of .{1,60}? and accident", text, re.I)
    if not m:
        return out
    win = text[max(0, m.start() - 900): m.start() + 2600]
    fields: dict[str, str] = {}
    comps: list[tuple[str, str]] = []
    vname = flag = vtype = imo = ""
    for lm in _LINE.finditer(win):
        label, val = re.sub(r"\s+", " ", lm.group("label")).strip(" :"), lm.group("val")
        if _VNAME.match(label):
            vname = vname or val.strip()
        elif re.match(r"^flag$|^port of registry & flag$|^flag state$", label, re.I):
            flag = flag or re.sub(r"^.*&\s*", "", val).strip()[:40]
        elif re.match(r"^type$|^vessel type$", label, re.I):
            vtype = vtype or val.strip()[:80]
        elif re.match(r"^imo( number| no\.?)?$", label, re.I):
            d = re.sub(r"\D", "", val)
            imo = imo or (d if len(d) == 7 else "")
        elif _OWNER.match(label):
            comps.append((val, "owner and manager" if re.search(r"manager|&$", label, re.I) else "owner"))
        elif _MANAGER.match(label):
            comps.append((val, "manager"))
        elif _OPERATOR.match(label):
            comps.append((val, "operator"))
        elif re.match(r"^classification society$", label, re.I):
            comps.append((val, "classification society"))
    if not vname:
        tm = re.search(r"PARTICULARS OF (.{2,60}?) AND ACCIDENT", win, re.I)
        vname = tm.group(1).strip() if tm else ""
    vname = re.sub(r"\s+", " ", vname).strip(" .")
    if vname and len(vname) <= 60 and not _NOT.match(vname):
        out["vessels"].append({"name": vname, "imo": imo, "flag": flag, "type": vtype})
    seen = set()
    for val, role in comps:
        c = _company(val)
        if c and (c.lower(), role) not in seen:
            seen.add((c.lower(), role))
            out["companies"].append({"name": c, "role": role})
    return out


def run(links: list[str] | None = None) -> None:
    from loader.recalls import core
    n_docs = n_v = n_c = 0
    with db.connect() as conn:
        rows = conn.execute("""SELECT d.link, d.title, t.text FROM maib.documents d JOIN LATERAL
                               (SELECT text FROM maib.document_text WHERE link = d.link ORDER BY chars DESC LIMIT 1) t ON true
                               WHERE %s::text[] IS NULL OR d.link = ANY(%s)""", (links, links)).fetchall()
        conn.execute("DELETE FROM maib.entities e WHERE e.model = %s AND (%s::text[] IS NULL OR e.link = ANY(%s))", (MODEL, links, links))
        have_llm = {r[0] for r in conn.execute("SELECT DISTINCT link FROM maib.entities").fetchall()}
        for link, title, text in rows:
            if link in have_llm or not text:
                continue
            p = parse(title or "", text)
            if not p["vessels"] and not p["companies"]:
                continue
            n_docs += 1
            for v in p["vessels"]:
                conn.execute("INSERT INTO maib.entities (link, kind, name, name_key, role, detail, model) VALUES (%s,'vessel',%s,%s,%s,%s,%s)",
                             (link, v["name"][:120], ("imo" + v["imo"]) if v["imo"] else v["name"].upper()[:80], v["type"][:80],
                              " ".join(x for x in (f"IMO {v['imo']}" if v["imo"] else "", v["flag"]) if x)[:80], MODEL))
                n_v += 1
            for c in p["companies"]:
                conn.execute("INSERT INTO maib.entities (link, kind, name, name_key, role, model) VALUES (%s,'company',%s,%s,%s,%s)",
                             (link, c["name"][:160], core(c["name"]), c["role"][:60], MODEL))
                n_c += 1
        conn.commit()
    print(f"maib_rules: {n_docs} documents, {n_v} vessels, {n_c} companies", flush=True)


def ukmatch(links: list[str] | None = None) -> None:
    """Company entities -> Companies House (uk_companies.company) by exact name core, only when exactly one live company has it.
    Rows go to xlinks (src maib_report, dst uk_company) with linker 'maib_uk'."""
    from loader.uk_companies import core_uk
    with db.connect() as conn:
        if conn.execute("SELECT to_regclass('uk_companies.company') IS NULL").fetchone()[0]:
            print("maib_rules: no uk_companies.company")
            return
        ents = conn.execute("""SELECT DISTINCT e.name, e.role, d.slug, left(d.title, 160) FROM maib.entities e JOIN maib.documents d USING (link)
                               WHERE e.kind = 'company' AND d.slug IS NOT NULL AND e.role <> 'classification society'
                               AND (%s::text[] IS NULL OR d.link = ANY(%s))""", (links, links)).fetchall()
        conn.execute("DELETE FROM xlinks WHERE linker = 'maib_uk' AND (%s::text[] IS NULL OR src_key IN "
                     "(SELECT slug FROM maib.documents WHERE link = ANY(%s)))", (links, links))
        n = 0
        for name, role, slug, title in ents:
            core = core_uk(name)
            if not core or len(core) < 5:
                continue
            hits = conn.execute("""SELECT company_number, name FROM uk_companies.company WHERE name_core = %s AND status LIKE 'Active%%' LIMIT 3""",
                                (core,)).fetchall()
            if len(hits) != 1:
                continue
            conn.execute("""INSERT INTO xlinks (src_kind, src_key, src_name, src_state, dst_kind, dst_key, dst_name, how, linker)
                            VALUES ('maib_report', %s, %s, NULL, 'uk_company', %s, %s, %s, 'maib_uk') ON CONFLICT DO NOTHING""",
                         (slug, title, hits[0][0], hits[0][1], f"company named in the report as {role} ({name}; exact name match to a live Companies House record)"))
            n += 1
        conn.commit()
        print(f"maib_rules: {n} Companies House links written to xlinks", flush=True)


def status() -> None:
    with db.connect() as conn:
        print(conn.execute("SELECT model, kind, count(*) FROM maib.entities GROUP BY 1, 2 ORDER BY 1, 2").fetchall())
        print(conn.execute("SELECT linker, count(*) FROM xlinks WHERE linker IN ('maib','maib_uk') GROUP BY 1").fetchall())


if __name__ == "__main__":
    {"run": run, "ukmatch": ukmatch, "status": status}[sys.argv[1]]()
