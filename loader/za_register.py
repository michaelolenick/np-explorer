"""South Africa: Parliament's Register of Members' Interests (PDF) -> schema za.register_entries (owner, 2026-12-10).

Source: the register PDFs Parliament's Joint Committee on Ethics and Members' Interests publishes yearly, linked from
https://pmg.org.za/page/Register%20of%20Members (listed in EDITIONS). Each is 600-750 pages: members grouped by party, 13 numbered
sections each (shares, employment, directorships, consultancies, sponsorships, gifts, loans, travel, land, pensions, rented property,
income-generating assets, trusts). `pdftotext -layout` gives the text; this module splits it by member, section and row by rules (no AI)
and keeps every row's raw text plus its columns, with the source URL and retrieval time. Members are tied to PMG members by surname
plus initials only when that is unique; the rest wait in za.register_unmatched.

    python -m loader.za_register run [--editions 2026,2025,2024]
    python -m loader.za_register status
update() (run monthly by `python -m loader.za_pmg update`) loads an edition only when the register page links a new PDF.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from loader import db
from loader import fetch as polite   # this module has its own fetch(year), so the helper is imported under another name

ROOT = Path("/bulk/za/register")
EDITIONS = {
    "2026": ("June 2026", "https://static.pmg.org.za/Register_of_members_interests_june_2026.pdf"),
    "2025": ("June 2025", "https://static.pmg.org.za/Register_of_members_interests_june_2025.pdf"),
    "2024": ("October 2024", "https://static.pmg.org.za/Register_of_members_interests_october_2024_.pdf"),
    "2023": ("2023", "https://static.pmg.org.za/Register_of_Members_Interests_2023.pdf"),
}
SECTIONS = {1: "Shares and other financial interests", 2: "Remunerated employment or work outside Parliament", 3: "Directorships and partnerships",
            4: "Consultancies and retainerships", 5: "Sponsorships", 6: "Gifts and hospitality", 7: "Benefits and interest-free loans", 8: "Travel",
            9: "Ownership in land and property", 10: "Pensions", 11: "Rented property", 12: "Income-generating assets", 13: "Trusts"}
ENTITY_SECTIONS = {1, 2, 3, 4, 5, 7, 12, 13}          # the first column names a company, employer, sponsor, trust ...

DDL = """
CREATE SCHEMA IF NOT EXISTS za;
CREATE TABLE IF NOT EXISTS za.register_entries (id bigserial PRIMARY KEY, edition text NOT NULL, edition_label text, member_name text NOT NULL, member_key text,
    party text, pmg_member_id integer, section_no integer NOT NULL, section text, row_no integer, text text, cols jsonb, entity_name text, entity_norm text,
    source_url text, retrieved_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS za_reg_member ON za.register_entries (edition, member_key);
CREATE INDEX IF NOT EXISTS za_reg_entity ON za.register_entries (entity_norm) WHERE entity_norm IS NOT NULL;
CREATE INDEX IF NOT EXISTS za_reg_pmg ON za.register_entries (pmg_member_id);
CREATE TABLE IF NOT EXISTS za.register_members (edition text NOT NULL, member_name text NOT NULL, member_key text, party text, pmg_member_id integer, n_entries integer,
    source_url text, retrieved_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (edition, member_name));
CREATE TABLE IF NOT EXISTS za.register_unmatched (edition text, member_name text, member_key text, why text);
"""
TITLES = r"mr|ms|mrs|miss|dr|doctor|prof|professor|adv|advocate|hon|rev|reverend|inkosi|chief|lt|gen|col|ing|kgosi|nkosi|prince|princess|bishop|pastor|ds|me"
MEMBER_RX = re.compile(r"^\s*(\d{1,2})\.(\d{1,3})\s+([^\d.][^.]*?,\s.+?)\s*$")
SECTION_RX = re.compile(r"^\s*(\d{1,2})\.\s+([A-Z][A-Z ,&/'’-]{4,})\s*$")
HEADER_RX = re.compile(r"^\s*(Name of|Description|Source|Number of|Nature|Type of|Area where|Square|Duration|Purpose|the Sponsorship|Located|Property|Public|Trustee|Nominal|Value|Meters|Rented|and its Usage|Description of)", re.I)
PAGE_RX = re.compile(r"^\s*\d{1,4}\s*$")


def key_of(name: str) -> str:
    """'Abader, Mrs. Zelna Saira' and 'Abader, Ms ZS' -> 'abader zs' (surname + given-name initials; titles dropped)."""
    if "," not in name:
        return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
    sur, given = name.split(",", 1)
    sur = re.sub(r"\(.*?\)", " ", sur)
    toks = [t for t in re.split(r"[\s.]+", given.strip()) if t and not re.fullmatch(TITLES, t.lower())]
    init = "".join(t[0] if len(t) > 1 or not t.isupper() else t for t in (re.sub(r"[^A-Za-z]", "", t) for t in toks) if t)
    if len(toks) == 1 and toks[0].isupper() and len(toks[0]) <= 4:
        init = toks[0]                                   # already initials ('ZS')
    return (re.sub(r"[^a-z0-9]+", " ", sur.lower()).strip() + " " + init.lower()).strip()


def ent_norm(s: str | None) -> str | None:
    if not s:
        return None
    s = re.sub(r"\b(pty|ltd|limited|proprietary|\(pty\)|inc|cc|npc|soc|trust|the)\b\.?", " ", s.lower())
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s or None


def parse(text: str):
    """Yield (member_name, party, section_no, row_no, row_text, cols) from one register's pdftotext -layout output."""
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines) if re.match(r"^\s*1\.1\s", l) and "...." not in l), 0)
    member = party = None
    sec = None
    row, rows_n, in_header, block = [], 0, False, []
    out = []

    def flush():
        nonlocal block, rows_n
        if block and member and sec:
            rows_n += 1
            first = [re.split(r"\s{2,}", b.strip()) for b in block]
            cols = first[0]
            ent = " ".join(f[0] for f in first if f and len(f[0]) > 0) if sec in ENTITY_SECTIONS else None
            if sec in ENTITY_SECTIONS and len(first) > 1:
                ent = " ".join(f[0] for f in first if f)
            out.append((member, party, sec, rows_n, "\n".join(b.strip() for b in block), cols, ent))
        block = []

    i = start
    expecting_party = False
    while i < len(lines):
        l = lines[i]
        m = MEMBER_RX.match(l)
        if m and "...." not in l and not SECTION_RX.match(l):
            flush()
            member, sec, rows_n, in_header = m.group(3).strip(), None, 0, False
            expecting_party = True
            i += 1
            continue
        if expecting_party and l.strip() and not PAGE_RX.match(l):
            party, expecting_party = l.strip(), False
            i += 1
            continue
        s = SECTION_RX.match(l)
        if s and int(s.group(1)) in SECTIONS and member:
            flush()
            sec, rows_n, in_header = int(s.group(1)), 0, True
            i += 1
            continue
        if sec is None or not l.strip():
            if not l.strip() and in_header:
                in_header = False if block == [] and False else in_header
            if not l.strip():
                if not in_header:
                    flush()
                elif in_header and i + 1 < len(lines) and lines[i + 1].strip() and not HEADER_RX.match(lines[i + 1]):
                    in_header = False
            i += 1
            continue
        if PAGE_RX.match(l):
            i += 1
            continue
        if in_header:
            if HEADER_RX.match(l):
                i += 1
                continue
            in_header = False
        if re.match(r"^\s*Nothing to disclose\s*$", l, re.I):
            flush()
            i += 1
            continue
        block.append(l)
        i += 1
    flush()
    return out


def fetch(year: str) -> Path | None:
    """The edition's PDF: kept when already on disk, otherwise through loader.fetch (archived, paced, off-peak; --from-archive restores it).
    None when the download was deferred to the quiet hours."""
    label, url = EDITIONS[year]
    ROOT.mkdir(parents=True, exist_ok=True)
    pdf = ROOT / f"register_{year}.pdf"
    if polite.FROM_ARCHIVE or not pdf.exists():
        r = polite.download(url, pdf, source="za_register", status=print)
        if r.deferred or r.path is None:
            return None
    return pdf


def run(editions: list[str]) -> None:
    conn = db.connect()
    conn.execute(DDL)
    conn.commit()
    pm = {}
    for pid, name in conn.execute("SELECT pmg_id, name FROM za.members").fetchall():
        pm.setdefault(key_of(name), []).append(pid)
    for year in editions:
        label, url = EDITIONS[year]
        pdf = fetch(year)
        if pdf is None:
            print(f"{year}: download deferred to the quiet hours; nothing new this run", flush=True)
            continue
        txt = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True, check=True).stdout
        rows = parse(txt)
        conn.execute("DELETE FROM za.register_entries WHERE edition = %s", (year,))
        conn.execute("DELETE FROM za.register_members WHERE edition = %s", (year,))
        conn.execute("DELETE FROM za.register_unmatched WHERE edition = %s", (year,))
        members: dict[str, dict] = {}
        for member, party, sec, rn, text, cols, ent in rows:
            k = key_of(member)
            members.setdefault(member, {"party": party, "key": k, "n": 0})["n"] += 1
        for member, party in {(m, v["party"]) for m, v in members.items()} | set():
            pass
        # members with no entries at all ("Nothing to disclose" everywhere) are still members of the register
        for line in txt.splitlines():
            mm = MEMBER_RX.match(line)
            if mm and "...." not in line:
                members.setdefault(mm.group(3).strip(), {"party": None, "key": key_of(mm.group(3).strip()), "n": 0})
        for member, v in members.items():
            cand = pm.get(v["key"], [])
            pid = cand[0] if len(cand) == 1 else None
            v["pid"] = pid
            conn.execute("""INSERT INTO za.register_members (edition, member_name, member_key, party, pmg_member_id, n_entries, source_url) VALUES (%s,%s,%s,%s,%s,%s,%s)
                            ON CONFLICT DO NOTHING""", (year, member, v["key"], v["party"], pid, v["n"], url))
            if pid is None:
                conn.execute("INSERT INTO za.register_unmatched (edition, member_name, member_key, why) VALUES (%s,%s,%s,%s)",
                             (year, member, v["key"], "no PMG member with this surname+initials" if not cand else f"{len(cand)} PMG members share this key"))
        for member, party, sec, rn, text, cols, ent in rows:
            v = members[member]
            conn.execute("""INSERT INTO za.register_entries (edition, edition_label, member_name, member_key, party, pmg_member_id, section_no, section, row_no, text, cols,
                            entity_name, entity_norm, source_url) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)""",
                         (year, label, member, v["key"], party, v["pid"], sec, SECTIONS[sec], rn, text, json.dumps(cols), ent, ent_norm(ent), url))
        conn.commit()
        print(f"{year}: {len(members)} members, {len(rows)} entries, {sum(1 for v in members.values() if v['pid'])} tied to PMG members", flush=True)


PAGE = "https://pmg.org.za/page/Register%20of%20Members"
PDF_RX = re.compile(r"""https?://static\.pmg\.org\.za/[^"'<> ]*[Rr]egister[^"'<> ]*?[Mm]embers[^"'<> ]*?\.pdf""")


def new_editions(html: str, known: set[str]) -> dict[str, tuple[str, str]]:
    """{year: (label, url)} for register PDFs on the page that are newer than every edition held. known: years held or listed."""
    out = {}
    for url in PDF_RX.findall(html):
        y = re.findall(r"(20\d\d)", url.rsplit("/", 1)[-1])
        if not y or not known or y[-1] <= max(known):
            continue
        name = url.rsplit("/", 1)[-1][:-4]
        month = re.search(r"(january|february|march|april|may|june|july|august|september|october|november|december)", name, re.I)
        out[y[-1]] = (f"{month.group(1).title()} {y[-1]}" if month else y[-1], url)
    return out


def update(conn) -> int:
    """Look for a newer edition on PMG's register page and load it. Returns the number of entries loaded."""
    r = polite.get(PAGE, timeout=60)
    r.raise_for_status()
    held = {e for (e,) in conn.execute("SELECT DISTINCT edition FROM za.register_members").fetchall()}
    conn.commit()
    if not PDF_RX.search(r.text):
        raise RuntimeError("za_register: no register PDF links found on the PMG page (page changed?)")
    found = new_editions(r.text, held | set(EDITIONS))
    if not found:
        print("za_register: no new edition", flush=True)
        return 0
    EDITIONS.update(found)
    run(sorted(found))
    return conn.execute("SELECT count(*) FROM za.register_entries WHERE edition = ANY(%s)", (list(found),)).fetchone()[0]


def status() -> None:
    conn = db.connect()
    try:
        print(conn.execute("SELECT edition, count(*), count(pmg_member_id) FROM za.register_members GROUP BY 1 ORDER BY 1 DESC").fetchall())
        print(conn.execute("SELECT edition, section_no, count(*) FROM za.register_entries GROUP BY 1,2 ORDER BY 1 DESC,2").fetchall())
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print("not created yet:", str(e)[:80])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--editions", default="2026,2025,2024")
    a = ap.parse_args()
    run([e for e in a.editions.split(",") if e in EDITIONS]) if a.cmd == "run" else status()
