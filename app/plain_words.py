"""Search without AI (owner, 2026-12-24): when the model that reads questions is out of money, failing, slow or resting, the person
still gets results. The question is cut down to the name in it ("who funds Doctors Without Borders USA?" -> "Doctors Without Borders
USA") for the ordinary name search, and leaderboards whose names fit the question are linked above the results. Nothing here calls a model."""
from __future__ import annotations

import logging
import re

log = logging.getLogger("np")

# why the model gave no reading -> these searches run on the words that matter instead of the whole sentence
AI_OUT = {"unavailable", "timeout", "error", "off", "cap", "limit"}
_ASK = set("""who whom whose what which where when how why is are was were be been do does did has have had the a an of in at for on
and or to from by with about into it its their his her they them that this these those there much many most more less least some any all
me my i we you us tell show list find give gives gave given get gets got getting make makes made making pay pays paid paying earn earns
earned take takes run runs lead leads led sit sits work works spend spends spent spending receive receives received fund funds funded
funders funding donate donates donated support supports supported lobby lobbies lobbied lobbying sponsor sponsors own owns owned hold
holds invest invests file filed highest lowest biggest largest smallest top best worst highest-paid best-paid salary salaries
compensation money dollars million billion revenue revenues income budget budgets assets grant grants contract contracts federal
government ceo cfo president director directors executive executives officer officers board boards member members trustee trustees staff
employee employees people person name names year years over under than between since during last recent latest nonprofit nonprofits
charity charities organization organizations foundation foundations company companies""".split())
_SMALL = {"of", "the", "and", "for", "without", "on", "in", "&", "at", "to"}


def _words(question: str) -> list[str]:
    q = re.sub(r"['\u2019]s\b", "", question or "")
    return re.findall(r"[^\s,;:?!\"()\u201c\u201d]+", q)


def _known(question: str) -> str | None:
    """The longest name of two words or more in the question that the site knows as an organization."""
    try:
        from app import aliases
        found = [h["text"] for h in aliases.hints(question)]
    except Exception:  # noqa: BLE001
        return None
    found = [t for t in found if len(t.split()) >= 2 and not all(w in _ASK for w in t.lower().split())]
    return max(found, key=len) if found else None


def _capitalized(words: list[str]) -> str | None:
    """The longest run of capitalized words after the first ("the Metropolitan Museum of Art"); small words only inside it."""
    from app.seo import STATE_NAMES
    places = {n.lower() for n in STATE_NAMES.values()} | {s.lower() for s in STATE_NAMES} | {"us", "usa", "uk", "america"}
    runs, run = [], []
    for w in words[1:] + ["."]:
        w = w.rstrip(".") or w
        if w[:1].isupper() and w.lower() not in _ASK - {"foundation"}:
            run.append(w)
        elif run and w.lower() in _SMALL:
            run.append(w)
        else:
            while run and run[-1].lower() in _SMALL:
                run.pop()
            if run:
                runs.append(" ".join(run))
            run = []
    runs = [r for r in runs if r.lower() not in places]
    return max(runs, key=len) if runs else None


def subject(question: str) -> str:
    """What to look up by name. The question itself when nothing in it stands out."""
    words = _words(question)
    name = _known(question) or _capitalized(words)
    if name:
        return name
    left = [w for w in words if w.lower() not in _ASK and not re.fullmatch(r"(?:19|20)\d\d", w)]
    return " ".join(left) or question.strip()


def leaderboards(question: str, most: int = 4) -> list[dict]:
    """Leaderboards sharing at least two of the question's words with their name, best first: [{slug, title}]."""
    try:
        from app import boards
        stop = {"who", "what", "which", "how", "the", "and", "for", "are", "was", "were", "did", "does", "their", "most", "from", "that",
                "with", "get", "much", "many"}
        same = {"spent": "spend", "paid": "pay", "gave": "give", "given": "give", "sold": "sell", "bought": "buy"}
        stem = lambda w: re.sub(r"(?:ies|es|s|ed|ing)$", "", same.get(w, w))      # noqa: E731
        want = {stem(w) for w in re.findall(r"[a-z]{3,}", question.lower()) if w not in stop}
        scored = []
        for b in boards.visible():
            if not boards.meta().get(b.slug):
                continue
            have = {stem(w) for w in re.findall(r"[a-z]{3,}", f"{b.title} {b.slug}".lower()) if w not in stop}
            title = {stem(w) for w in re.findall(r"[a-z]{3,}", b.title.lower()) if w not in stop}
            n = len(want & have)
            if n >= 2:
                scored.append((-n, len(title), b.slug, b.title))
        return [{"slug": s, "title": t} for _, _, s, t in sorted(scored)[:most]]
    except Exception:  # noqa: BLE001 - an extra; never fails the search
        log.exception("plain words: leaderboards")
        return []
