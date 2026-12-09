"""What a press release says, read by rule (no paid model), and what it links to in FURP.

For each release not yet read: media contacts (name, email, phone as printed in the release), people named (said / title patterns),
topics (keyword rules), and the numbers and claims stated (dollar amounts, percentages, quantities, each with its sentence). Then the
cross-references: the organization to FURP nonprofits (990s) and to EPA, FERC and the other datasets by name, and a flag on a claim that
conflicts with FURP data (a possible story: always labeled, always with both numbers and both sources, never a conclusion).
"""
from __future__ import annotations

import re
import sys

from loader import db
from loader.press import norm

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.-])?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)")
CONTACT_HEAD = re.compile(r"(?:media|press|news|general)?\s*contacts?\s*[:\n]|for (?:more )?(?:information|media inquiries|press inquiries)[^:\n]{0,40}[:\n]|media inquiries[:\n]|press inquiries[:\n]", re.I)
NAME = r"[A-Z][a-zA-Z'’.-]+(?:\s+[A-Z][a-zA-Z'’.-]+){1,3}"
TITLES = r"(?:executive director|managing director|deputy director|director|president|vice president|ceo|chief [a-z]+ officer|co-founder|founder|chair(?:man|woman|person)?|spokes(?:person|man|woman)|senior [a-z]+(?:\s[a-z]+)?|policy [a-z]+|campaign[s]? [a-z]+|attorney|staff attorney|scientist|professor|commissioner|senator|representative|governor|secretary|administrator|mayor)"
SAID = re.compile(rf"(?:said|says|stated|added|noted|explained|according to|commented)\s+(?:(?:Dr|Mr|Ms|Mrs|Rep|Sen)\.?\s+)?({NAME})(?:,\s+(?:the\s+|a\s+)?({TITLES}[^.,;”\"]{{0,70}}))?")
TITLED = re.compile(rf"({NAME}),\s+(?:the\s+|a\s+)?({TITLES}(?:\s+(?:of|at|for|with)\s+[A-Z][^.,;”\"]{{2,60}})?)")
NOT_NAMES = re.compile(r"^(The|This|That|These|United|Press|Media|Contact|For|Read|Learn|About|Click|Visit|Share|Follow|Sign|Join|Donate|Subscribe|New|North|South|East|West|Washington|San|Los|New York)\b")
TOPICS = {
    "climate change": r"climate|greenhouse|global warming|carbon|net[- ]zero|decarboni",
    "renewable energy": r"solar|wind (?:power|farm|energy|turbine)|renewable|geothermal|clean energy|battery storage|offshore wind",
    "fossil fuels": r"\boil\b|natural gas|\bcoal\b|pipeline|fracking|\blng\b|petroleum|drilling|refiner",
    "water": r"drinking water|water quality|\briver|watershed|clean water|wetland|\bwater\b",
    "wildlife and biodiversity": r"wildlife|endangered|species|biodiversity|habitat|\bbirds?\b|pollinator",
    "forests and land": r"forest|public lands?|national (?:park|monument|forest)|logging|wilderness|conservation easement|rewild",
    "oceans and coasts": r"ocean|marine|coastal|fisher|sea level|\bwhales?\b|reef",
    "pollution and toxics": r"pollut|toxic|\bpfas\b|emission|air quality|smog|\bsoot\b|chemical|contaminat|lead pipes?",
    "environmental justice": r"environmental justice|frontline communit|disproportionate|communities of color|tribal|indigenous",
    "policy and legislation": r"legislation|\bbill\b|congress|senate|\brule\b|regulation|\bepa\b|executive order|ballot|rulemaking|appropriations",
    "litigation": r"lawsuit|\bsued?\b|court|\bfiled\b.{0,40}(?:complaint|petition|suit)|injunction|settlement|appeal",
    "transportation": r"electric vehicle|\bevs?\b|transit|emissions standards|fuel economy|charging station",
    "agriculture and food": r"agricultur|farm|\bfood\b|pesticide|regenerative|livestock",
    "waste and plastics": r"plastic|recycl|\bwaste\b|landfill|packaging",
    "finance and business": r"investor|\bfinancial|\besg\b|shareholder|corporate|banks?\b|divest|green bond",
    "public health": r"\bhealth\b|asthma|cancer|heat[- ]related|children's health",
}
TOPIC_RX = {k: re.compile(v, re.I) for k, v in TOPICS.items()}
UNITS = (r"(?:percent|%|million|billion|thousand|trillion|tons?|tonnes|metric tons|acres?|hectares?|megawatts?|MW|gigawatts?|GW|gigawatt-hours|GWh|kilowatts?|barrels|gallons|"
         r"miles|jobs|members|supporters|households|homes|people|communities|species|trees|dollars|cars|vehicles|metric tons of CO2)")
NUM = re.compile(rf"(\$\s?\d[\d,]*(?:\.\d+)?\s?(?:million|billion|thousand|trillion|[MBK])?|\d[\d,]*(?:\.\d+)?\s?{UNITS}\b(?:\s+(?:of|in|by)\b)?)", re.I)
SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z“\"])")


def contacts(text: str) -> list[dict]:
    out, seen = [], set()
    for m in CONTACT_HEAD.finditer(text):
        blk = text[m.end():m.end() + 500]
        lines = [l.strip() for l in blk.split("\n") if l.strip()][:8]
        for i, line in enumerate(lines):
            em, ph = EMAIL.search(line), PHONE.search(line)
            if not (em or ph):
                continue
            nm = re.match(rf"({NAME})", line.strip("*-• "))
            role = None
            if not nm and i > 0:
                nm = re.match(rf"({NAME})", lines[i - 1])
            if nm:
                tail = line[nm.end():] if line.startswith(nm.group(1)) else ""
                rm = re.match(r"[,|–—-]\s*([A-Za-z &/,]{3,60}?)(?=\s*[|,(–—-]|\s+\d|\s+[\w.]+@|$)", tail.strip())
                role = rm.group(1).strip(" ,") if rm else None
            k = ((em.group(0).lower() if em else ""), (ph.group(0) if ph else ""))
            if k in seen:
                continue
            seen.add(k)
            out.append({"name": nm.group(1) if nm and not NOT_NAMES.match(nm.group(1)) else None, "email": em.group(0) if em else None,
                        "phone": ph.group(0) if ph else None, "role": role})
        if out:
            break
    if not out:                                      # no labeled block: addresses and numbers in the last lines, where contacts usually are
        tail = text[-700:]
        for em in EMAIL.findall(tail)[:3]:
            if not re.search(r"(?:noreply|no-reply|unsubscribe)", em, re.I):
                out.append({"name": None, "email": em, "phone": None, "role": None})
    return out[:6]


def people(text: str, org: str) -> list[dict]:
    out, seen = [], set()
    for rx in (SAID, TITLED):
        for m in rx.finditer(text):
            name = re.sub(r"\s+", " ", m.group(1)).strip(" .")
            if NOT_NAMES.match(name) or len(name.split()) < 2 or norm(name) in seen:
                continue
            seen.add(norm(name))
            role = (m.group(2) or "").strip(" ,.") or None
            out.append({"name": name, "name_norm": norm(name), "role": role[:120] if role else None, "org": org})
    return out[:15]


def topics(title: str, text: str) -> list[str]:
    blob = title + "\n" + text[:6000]
    found = [(len(rx.findall(blob)), k) for k, rx in TOPIC_RX.items()]
    return [k for n, k in sorted(found, reverse=True) if n >= 2 or (n >= 1 and k in title.lower() or n >= 1 and TOPIC_RX[k].search(title))][:6]


def _num(s: str) -> tuple[float | None, str | None, str]:
    m = re.match(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s?(million|billion|thousand|trillion|M|B|K)?", s, re.I)
    if m:
        v = float(m.group(1).replace(",", ""))
        mult = {"thousand": 1e3, "k": 1e3, "million": 1e6, "m": 1e6, "billion": 1e9, "b": 1e9, "trillion": 1e12}.get((m.group(2) or "").lower(), 1)
        return v * mult, "USD", "money"
    m = re.match(rf"(\d[\d,]*(?:\.\d+)?)\s?({UNITS})", s, re.I)
    if m:
        v = float(m.group(1).replace(",", ""))
        u = m.group(2).lower().replace("percent", "%")
        return v, u, ("percent" if u == "%" else "quantity")
    return None, None, "quantity"


def claims(text: str) -> list[dict]:
    out, seen = [], set()
    for sent in SENT.split(text[:12000].replace("\n", " ")):
        sent = sent.strip()
        if not (20 < len(sent) < 420):
            continue
        for m in NUM.finditer(sent):
            v, u, kind = _num(m.group(1))
            if v is None or (kind == "quantity" and u in ("people", "dollars") and v < 10):
                continue
            key = (sent[:80], v)
            if key in seen:
                continue
            seen.add(key)
            out.append({"sentence": sent[:400], "number": v, "unit": u, "kind": kind})
            break
    return out[:25]


# --- cross-references -------------------------------------------------------------------------------------------------------------

def xref(conn, rid: int, org_name: str, ein: str | None, text: str) -> None:
    from app.names import normalize_org
    conn.execute("DELETE FROM press.xrefs WHERE release_id = %s", (rid,))
    on = normalize_org(org_name)
    orgs = []
    if ein:
        orgs = conn.execute("SELECT ein, name, city, state, latest_total_revenue AS rev FROM organizations WHERE ein = %s", (ein,)).fetchall()
    if not orgs and on:
        orgs = conn.execute("""SELECT ein, name, city, state, latest_total_revenue AS rev FROM organizations WHERE name_norm = %s
                               ORDER BY latest_total_revenue DESC NULLS LAST LIMIT 4""", (on,)).fetchall()
    for i, o in enumerate(orgs):
        conn.execute("INSERT INTO press.xrefs (release_id, kind, key, label, url, confidence, note) VALUES (%s,'nonprofit',%s,%s,%s,%s,%s)",
                     (rid, o[0], o[1], f"/org/{o[0]}", "exact" if (ein or len(orgs) == 1) else "name match, several candidates",
                      f"{o[2] or ''}, {o[3] or ''}; latest revenue {('$' + format(int(o[4]), ',')) if o[4] else 'not available'}"))
    for kind, sql, url in (("epa", "SELECT name_norm, name FROM epa.defendant_totals WHERE name_norm = %s LIMIT 1", "/epa/company/{}"),
                           ("ferc", "SELECT norm, norm FROM ferc.parties WHERE norm = %s LIMIT 1", "/energy/party/{}")):
        try:
            r = conn.execute(sql, (on,)).fetchone() if on else None
        except Exception:  # noqa: BLE001
            conn.rollback()
            r = None
        if r:
            conn.execute("INSERT INTO press.xrefs (release_id, kind, key, label, url, confidence, note) VALUES (%s,%s,%s,%s,%s,'name match',%s)",
                         (rid, kind, r[0], r[1], url.format(r[0].replace(" ", "%20")), "same normalized name; check it is the same organization"))
    if orgs and len(orgs) == 1 and orgs[0][4]:
        flag_claims(conn, rid, int(orgs[0][4]), orgs[0][0])


def flag_claims(conn, rid: int, revenue: int, ein: str) -> None:
    """A budget, revenue or 'raised' claim far from the organization's latest 990 total revenue is a possible story (both numbers shown)."""
    for r in conn.execute("""SELECT ctid, sentence, number FROM press.claims WHERE release_id = %s AND kind = 'money'
                             AND sentence ~* '(annual budget|operating budget|budget of|annual revenue|revenue of|raised|in revenue)'""", (rid,)).fetchall():
        v = float(r[2])
        if v >= 100_000 and revenue >= 100_000 and (v > 3 * revenue or v < revenue / 3):
            conn.execute("UPDATE press.claims SET flag = %s WHERE ctid = %s",
                         (f"Possible story: the release says ${v:,.0f}; the latest 990 on file (FURP) reports total revenue of ${revenue:,.0f}. "
                          f"Different years, scopes and definitions can explain a gap; check the filing at /org/{ein}.", r[0]))


# --- driver --------------------------------------------------------------------------------------------------------------------

def read_one(conn, rid: int, org: str, ein: str | None, title: str, body: str) -> None:
    for t in ("contacts", "people", "topics", "claims"):
        conn.execute(f"DELETE FROM press.{t} WHERE release_id = %s", (rid,))
    for c in contacts(body):
        conn.execute("INSERT INTO press.contacts (release_id, name, email, phone, role) VALUES (%s,%s,%s,%s,%s)", (rid, c["name"], c["email"], c["phone"], c["role"]))
    for p in people(body, org):
        conn.execute("INSERT INTO press.people (release_id, name, name_norm, role, org) VALUES (%s,%s,%s,%s,%s)", (rid, p["name"], p["name_norm"], p["role"], p["org"]))
    for t in topics(title, body):
        conn.execute("INSERT INTO press.topics (release_id, topic) VALUES (%s,%s)", (rid, t))
    for c in claims(body):
        conn.execute("INSERT INTO press.claims (release_id, sentence, number, unit, kind) VALUES (%s,%s,%s,%s,%s)", (rid, c["sentence"], c["number"], c["unit"], c["kind"]))
    xref(conn, rid, org, ein, body)
    conn.execute("UPDATE press.releases SET extracted = true WHERE id = %s", (rid,))


def run(force_xref: bool = False, limit: int = 5000) -> None:
    conn = db.connect()
    rows = conn.execute("""SELECT id, org_name, ein, title, body FROM press.releases WHERE (NOT extracted OR %s) ORDER BY id DESC LIMIT %s""", (force_xref, limit)).fetchall()
    for rid, org, ein, title, body in rows:
        try:
            with conn.transaction():
                read_one(conn, rid, org, ein, title, body or "")
        except Exception as e:  # noqa: BLE001
            print("extract failed", rid, type(e).__name__, str(e)[:80])
    conn.commit()
    print("read", len(rows), "releases")


if __name__ == "__main__":
    run(force_xref="--force" in sys.argv)
