"""Reasons (causes and contributing factors) of MAIB accidents, read from each document's text by rules (no LLM, no cost).
A document can have several reasons. Table maib.document_reasons(link, reason, basis, hits, evidence); the taxonomy lives here (REASONS).

basis 'conclusions': the pattern matched inside the report's CONCLUSIONS section (the investigators' own findings).
basis 'text': matched at least MIN_TEXT_HITS times (more for long documents) in the whole text of a document that has no conclusions section (safety bulletins,
preliminary examinations, digests); weaker, shown as such.

Run: python -m loader.maib_reasons run | status
"""
from __future__ import annotations

import re
import sys

from loader import db

MIN_TEXT_HITS = 3

# slug, label, group, regex (case-insensitive)
REASONS = [
    ("fatigue", "Fatigue and lack of sleep", "People", r"\bfatigue[d]?\b|\basleep\b|\bfell asleep\b|\bsleep (?:deprivation|loss|debt)|\bhours of rest\b|\btired(?:ness)?\b|\bdrows"),
    ("lookout", "Poor lookout or watchkeeping", "People", r"\b(?:poor|inadequate|no|insufficient|ineffective)\s+(?:visual\s+)?lookout|\blookout\b|\bnot keeping a (?:proper )?(?:look|watch)|\bwatchkeep|\bwatch ?keeper|\bsole (?:watch|lookout)"),
    ("situational-awareness", "Loss of situational awareness or distraction", "People", r"situational awareness|\bdistract|\bcomplacen|\bmobile phone|\bworkload\b|\bfocus(?:ed)? on\b.{0,30}\b(?:other|task)"),
    ("alcohol-drugs", "Alcohol or drugs", "People", r"\balcohol\b|\bintoxicat|\bunder the influence\b|\bdrunk\b|\bcannabis\b|\bcocaine\b|\bbreath test|\bdrugs?\b(?! (?:and|or) medic)"),
    ("training-experience", "Lack of training or experience", "People", r"\b(?:lack|absence|insufficient|inadequate)\s+of\s+(?:formal\s+)?(?:training|experience|familiari[sz]ation)|\binexperienc|\buntrained\b|\bnot (?:been )?(?:adequately |properly )?trained\b|\bcompetence\b|\bfamiliari[sz]ation\b"),
    ("communication", "Poor communication or bridge teamwork", "People", r"bridge resource management|\bBRM\b|\bcommunication\b.{0,60}\b(?:poor|ineffective|inadequate|lack|failed|breakdown|misunderstand)|\b(?:poor|ineffective|inadequate|lack of)\s+communication|master.pilot (?:information )?exchange|\bmisunderstand|\blanguage barrier|\bchallenge\b.{0,30}\bmaster"),
    ("commercial-pressure", "Commercial or time pressure", "Management", r"commercial pressure|time pressure|pressure to (?:complete|sail|meet|maintain)|\bschedule pressure|\bcost (?:saving|pressure)|\bcutting corners\b|\bshort ?cut"),
    ("safety-management", "Weak safety management, procedures or risk assessment", "Management", r"safety management system|\bSMS\b|\bISM Code\b|risk assessment|\bsafe system of work|\bno (?:formal |written )?(?:procedure|checklist)|\bprocedures? (?:were|was) not (?:followed|adhered|in place)|\bnot (?:been )?(?:followed|adhered)|\bsafety culture\b|\bpermit to work\b"),
    ("oversight", "Regulatory, survey or oversight gaps", "Management", r"\bflag state\b|\bclass(?:ification)? society\b|\bsurveyor|\bsurvey (?:regime|requirements?|did not)|\bregulat(?:ion|ory)\b.{0,40}\b(?:gap|did not|not require|exempt)|\bexempt(?:ed|ion)\b|\bcertificat(?:e|ion)\b.{0,40}\b(?:not|invalid|expired)|\bPSC\b|\bport state control"),
    ("navigation-error", "Navigation or passage planning error", "Navigation", r"passage plan|\bnavigational (?:error|warning|safety|decision)|\bposition fixing|\bpoor (?:navigat|passage)|\bnot (?:been )?(?:monitor|check)ed\b.{0,40}\bposition|\bcourse (?:alteration|was not|made good)|\bcross track|\bunder keel clearance|\bgrounded\b.{0,60}\bwaypoint"),
    ("collision-rules", "Collision regulations not followed", "Navigation", r"\bCOLREGs?\b|collision regulations|international regulations for preventing collisions|\brule (?:5|6|7|8|9|13|14|15|17|18|19)\b|\bgive-way\b|\bstand-on\b|\bcrossing situation\b|\bhead.on situation\b|\bovertaking situation\b"),
    ("autopilot", "Autopilot or watch alarm misuse", "Navigation", r"\bauto-?pilot\b|\bBNWAS\b|\bbridge navigational watch alarm|\bwatch alarm\b"),
    ("nav-equipment", "Navigation equipment used wrongly or not used", "Navigation", r"\bECDIS\b|\bradar\b.{0,60}\b(?:not|incorrect|misint|failed|setting)|\bAIS\b.{0,50}\b(?:not|failed|off)|\bARPA\b|\belectronic chart\b|\bcharts? (?:was|were) (?:not|out of date|outdated)"),
    ("pilotage", "Pilotage or berthing", "Navigation", r"\bpilotage\b|\bpilot (?:was|had|did|failed)\b|\bberthing\b.{0,50}\b(?:speed|approach|error)|\bberth(?:ed)? too\b|\bmooring (?:line|rope)s? (?:parted|snapped|failed)"),
    ("mechanical-failure", "Machinery or mechanical failure", "Equipment", r"\bmachinery\b.{0,50}\bfail|\b(?:engine|gearbox|propeller|shaft|crank|bearing|turbocharger|steering|rudder|winch|crane|pump|valve|hose|pipe|coupling|fastener|bolt|weld)\b.{0,60}\b(?:fail|fractur|broke|seiz|crack|corrod|leak|collaps)|\bmechanical failure\b|\bfatigue crack|\bcorrosion\b|\bwear\b.{0,30}\b(?:excessive|caused)|\bblackout\b|\bloss of (?:propulsion|steering|power)"),
    ("maintenance", "Poor maintenance or inspection", "Equipment", r"\bmaintenance\b.{0,60}\b(?:poor|inadequate|lack|not carried|not been|overdue|insufficient)|\b(?:poor|inadequate|lack of|insufficient)\s+(?:planned\s+)?maintenance|\bnot (?:been )?(?:regularly )?(?:inspected|maintained|serviced)|\bpoor(?:ly)? (?:condition|maintained)|\bdeteriorat"),
    ("design", "Design, ergonomics or modification", "Equipment", r"\bdesign\b.{0,60}\b(?:flaw|fault|weakness|inadequate|did not|poor|unsuitable)|\bunsuitable\b|\bmodif(?:ied|ication)s?\b.{0,60}\b(?:unapproved|unauthori[sz]ed|without|affect|reduced|stability)|\bergonom|\bnot (?:fit|suitable) for purpose"),
    ("fire-ignition", "Fire or explosion ignition source", "Equipment", r"\bignition source|\bshort.circuit|\belectrical (?:fault|arc|failure|overheat)|\boverheat|\bhot work\b|\bunburn|\bflammable (?:vapour|vapor|gas|liquid)|\bfuel (?:leak|spray|oil).{0,60}\b(?:ignit|hot surface|exhaust)|\blithium.ion|\bbattery\b.{0,50}\b(?:fire|thermal|charging)|\bspontaneous combustion|\bexplosi(?:on|ve atmosphere)"),
    ("stability-loading", "Stability, overloading or cargo securing", "Loading", r"\bstability\b|\boverload|\bfreeboard\b|\bdownflood|\bfree surface|\bcargo (?:shift|moved)|\bshift(?:ed|ing) of cargo|\blashing\b|\bcargo securing|\bunsecured\b|\bliquefaction\b|\bcapsiz|\bangle of loll|\bballast\b.{0,50}\b(?:incorrect|not|error)|\bflooding\b.{0,60}\b(?:unprotected|openings?|hatch|watertight|door)|\bwatertight (?:door|integrity)"),
    ("weather", "Weather or sea conditions", "Conditions", r"\b(?:heavy|adverse|bad|severe|rough|poor)\s+(?:weather|seas?)\b|\bgale\b|\bstorm\b|\bswell\b|\bbreaking (?:waves?|seas?)\b|\bwind (?:force|speed)\b.{0,40}\b(?:7|8|9|10|11|12|increas|gust)|\bfog\b|\brestricted visibility\b|\bstrong (?:tide|current|tidal stream)"),
    ("lifejackets-lsa", "Lifejackets, lifesaving appliances or distress alerting", "Survival", r"\blife ?jacket|\bPFD\b|\bpersonal flotation|\blifebuoy|\blife ?raft|\bEPIRB\b|\bimmersion suit|\bPLB\b|\bnot wearing\b|\bwas not wearing\b|\blifesaving appliance|\bman overboard recovery|\bMOB\b|\bkill cord\b|\bcut-?out (?:cord|device)"),
    ("overboard", "Fall or man overboard", "Survival", r"\bfell overboard|\bman overboard\b|\bwashed overboard|\bwent overboard|\bfallen overboard|\bwas lost overboard|\bthrown overboard|\bfell from\b.{0,30}\b(?:deck|rail|boat|vessel)|\bfall from height|\bfell into the water"),
    ("enclosed-space", "Enclosed space or toxic atmosphere", "Survival", r"\benclosed space|\boxygen[- ](?:depleted|deficien)|\basphyxia|\bhydrogen sulphide|\bH2S\b|\bcarbon monoxide|\btoxic (?:gas|fume|atmosphere)|\bgas detector|\brescue from (?:a |the )?(?:tank|hold|space)"),
    ("mooring-towing", "Mooring, towing or line handling", "Operations", r"\bsnap.?back\b|\bmooring (?:line|rope|winch|operation)|\bparted\b|\btow(?:line|rope|ing)\b.{0,60}\b(?:parted|broke|snapp|girt|tripp)|\bgirting\b|\btripping\b|\bshackle\b|\bbollard\b|\bwire(?: rope)? (?:parted|snapped|failed)"),
    ("fishing-gear", "Fishing gear or deck machinery", "Operations", r"\bnet drum\b|\bwarp\b|\btrawl (?:door|board|wire|winch)|\bhauling\b|\bshooting\b.{0,30}\b(?:gear|net|pot|creel)|\bentangle|\bsnagged\b|\bgear (?:snag|hang|got)|\bstern ramp\b|\bgilson\b|\bhydraulic (?:winch|hauler|crane)|\bcreel"),
    ("small-craft", "Small craft handling, leisure or passengers", "Operations", r"\brecreational\b|\bleisure craft\b|\bpersonal watercraft\b|\bjet ?ski\b|\brigid inflatable\b|\bRIB\b|\bangling\b|\bpassenger (?:injur|fell|trapp)|\bsea ?kayak|\bsailing (?:yacht|dinghy)|\bparty\b.{0,20}\bonboard|\bunlicensed\b"),
    ("security-health", "Medical, health or intentional act", "People", r"\bmedical (?:condition|emergency|incident|event)|\bheart attack|\bcardiac|\bunwell\b|\bsuicide\b|\bdeliberate(?:ly)? (?:act|ground|scuttl|sink)|\bsabotag|\bmental health|\bcarbon monoxide poison"),
]
_COMPILED = [(s, l, g, re.compile(rx, re.I | re.S)) for s, l, g, rx in REASONS]
SLUGS = {s for s, *_ in REASONS}

_HEAD = re.compile(r"^[ \t\x0c]*(?:SECTION[ \t]*\d+[ \t]*[-–:.]?[ \t]*)?(?:\d+[ \t.]+)?CONCLUSIONS?[ \t]*$", re.M)
_END = re.compile(r"^[ \t\x0c]*(?:SECTION[ \t]*\d+[ \t]*[-–:.]?[ \t]*)?(?:\d+[ \t.]+)?(?:RECOMMENDATIONS?|ACTION (?:TAKEN|TO BE TAKEN)|ANNEXES?|APPENDICES|SAFETY (?:ISSUES|RECOMMENDATIONS)|GLOSSARY)[ \t]*$", re.M)
_ISSUES = re.compile(r"safety issues? directly contributing to the (?:accident|incident|loss)[^\n]*", re.I)


def conclusions(text: str) -> str | None:
    """The CONCLUSIONS section of a report: the longest span between a CONCLUSIONS heading and the next major heading
    (a table-of-contents line gives a span of a few characters, so it loses)."""
    best = ""
    for m in _HEAD.finditer(text):
        e = _END.search(text, m.end())
        seg = text[m.end(): (e.start() if e else m.end() + 20000)]
        if len(seg) > 20000:
            seg = seg[:20000]
        if len(seg) > len(best):
            best = seg
    return best if len(best) >= 400 else None


def _snippet(text: str, m: re.Match) -> str:
    a = max(0, m.start() - 90)
    b = min(len(text), m.end() + 130)
    s = re.sub(r"\s+", " ", text[a:b]).strip()
    return ("…" if a else "") + s + ("…" if b < len(text) else "")


def classify(text: str) -> list[dict]:
    """[{reason, basis, hits, evidence}] for one document's text."""
    out = []
    conc = conclusions(text)
    scope, basis, need = (conc, "conclusions", 1) if conc else (text, "text", MIN_TEXT_HITS + len(text) // 20000)
    for slug, _label, _group, rx in _COMPILED:
        ms = list(rx.finditer(scope))
        if len(ms) >= need:
            out.append({"reason": slug, "basis": basis, "hits": len(ms), "evidence": _snippet(scope, ms[0])})
    return out


DDL = """CREATE TABLE IF NOT EXISTS maib.document_reasons (
  link text NOT NULL, reason text NOT NULL, basis text NOT NULL, hits integer NOT NULL, evidence text,
  PRIMARY KEY (link, reason));
CREATE INDEX IF NOT EXISTS maib_dr_reason ON maib.document_reasons (reason)"""


def run(links: list[str] | None = None) -> None:
    with db.connect() as conn:
        for stmt in DDL.split(";\n"):
            conn.execute(stmt)
        rows = conn.execute("""SELECT d.link, string_agg(t.text, E'\n' ORDER BY t.source) FROM maib.documents d
                               JOIN maib.document_text t USING (link) WHERE d.slug IS NOT NULL AND (%s::text[] IS NULL OR d.link = ANY(%s))
                               GROUP BY d.link""", (links, links)).fetchall()
        conn.execute("DELETE FROM maib.document_reasons WHERE %s::text[] IS NULL OR link = ANY(%s)", (links, links))
        n_docs = n = 0
        for link, text in rows:
            res = classify(text or "")
            n_docs += bool(res)
            for r in res:
                conn.execute("INSERT INTO maib.document_reasons (link, reason, basis, hits, evidence) VALUES (%s,%s,%s,%s,%s)",
                             (link, r["reason"], r["basis"], r["hits"], r["evidence"][:400]))
                n += 1
        conn.commit()
    print(f"maib_reasons: {len(rows)} documents read, {n_docs} with at least one reason, {n} document-reason rows", flush=True)


def status() -> None:
    with db.connect() as conn:
        print(conn.execute("SELECT reason, basis, count(*) FROM maib.document_reasons GROUP BY 1, 2 ORDER BY 1, 2").fetchall())


if __name__ == "__main__":
    {"run": run, "status": status}[sys.argv[1]]()
