"""FURP as a specialized chatbot (owner, 2026-11-28): successive questions and answers are one conversation.

A short running list of what was asked and a brief answer is kept in the visitor's own cookie (furp_chat, nothing
stored on the server). It is never shown unless asked for (/chat, or "show our conversation"). Its job is to let a
follow-up lean on the last subject: after "who are the competitors to walmart", "what are their concerns from their
s1" is read as Walmart's risk factors; "who is their CEO" becomes "who is Walmart's CEO".

  note(request, q, kind, id, name, topic, brief)   a page records its turn (render() writes the cookie)
  followup(request, raw)                           None, {"go": url} or {"q": rewritten question}
"""

from __future__ import annotations

import base64
import json
import re
import time
from urllib.parse import urlencode

COOKIE = "furp_chat"
MAX_TURNS = 12
MAX_COOKIE = 3500            # characters; the oldest turns drop first
FRESH = 3 * 3600             # a subject older than this is not carried into a new question

PRONOUN_RX = re.compile(r"\b(their|theirs|its|they|them|it|that company|the company|this company|that organi[sz]ation|"
                        r"the organi[sz]ation|this organi[sz]ation|that org|the org|that one)\b", re.I)
POSSESSIVE = {"their", "theirs", "its"}
SHOW_RX = re.compile(r"^(?:show|see|view|list|display)?\s*(?:me\s+)?(?:our|the|my)?\s*(?:conversation|chat|chat history|"
                     r"conversation history|history of (?:our|this) (?:chat|conversation))$|"
                     r"^what (?:have we|did we|did i|have i) (?:talked|discussed|asked|covered)(?: about| so far)?$|"
                     r"^what (?:were we|are we) (?:talking|discussing) about$", re.I)
RESET_RX = re.compile(r"^(?:start over|new topic|forget (?:that|it|this|everything)|clear (?:the )?(?:conversation|chat)|"
                      r"reset(?: the)? (?:conversation|chat))$", re.I)
EXTRA = set("from s1 s-1 filing filings 10-k 10k report annual about also then now again please and how much many".split())


def _enc(turns: list[dict]) -> str:
    while turns:
        s = base64.urlsafe_b64encode(json.dumps(turns, separators=(",", ":")).encode()).decode()
        if len(s) <= MAX_COOKIE:
            return s
        turns = turns[1:]
    return ""


def load(request) -> list[dict]:
    try:
        raw = request.cookies.get(COOKIE) or ""
        turns = json.loads(base64.urlsafe_b64decode(raw.encode()).decode()) if raw else []
    except (ValueError, TypeError):
        return []
    return [t for t in turns if isinstance(t, dict) and isinstance(t.get("q"), str)][-MAX_TURNS:]


def note(request, q: str, kind: str, id_: str, name: str, topic: str = "", brief: str = "") -> None:
    """A page records this turn (kind company|org|name|"" for no subject). Written to the cookie by render()."""
    request.state.chat_add = {"q": (q or "")[:120], "k": kind, "id": str(id_ or ""), "n": (name or "")[:80],
                              "t": topic or "", "a": re.sub(r"\s+", " ", brief or "")[:160], "ts": int(time.time())}


def apply(request, response) -> None:
    add = getattr(request.state, "chat_add", None)
    if not add:
        return
    turns = load(request)
    last = turns[-1] if turns else None
    if last and (last["k"], last["id"], last["t"], last["q"]) == (add["k"], add["id"], add["t"], add["q"]):
        return                                           # a reload is not a new turn
    response.set_cookie(COOKIE, _enc(turns + [add]), httponly=True, samesite="lax", secure=True)


def last_entity(request) -> dict | None:
    for t in reversed(load(request)):
        if t.get("k") and t.get("n") and time.time() - int(t.get("ts") or 0) < FRESH:
            return t
    return None


def history(request) -> list[dict]:
    return list(reversed(load(request)))


def _topic_of(s: str) -> str:
    from app import company_route as cr
    t = next((k for k, rx in cr.TOPIC_RX.items() if rx.search(s)), None)
    return t or ("peers" if cr.PEER_RX.search(s) else "")


def _leftover(s: str) -> list[str]:
    """Words of the question that name something: left after the topic words, pronouns and filler are taken out."""
    from app import company_route as cr
    rest = PRONOUN_RX.sub(" ", s)
    for rx in cr.TOPIC_RX.values():
        rest = rx.sub(" ", rest)
    rest = cr.PEER_RX.sub(" ", rest)
    stop = cr.FILLER | cr.PEER_FILLER | EXTRA
    return [w for w in re.findall(r"[A-Za-z0-9&'’.\-]+", rest) if w.lower() not in stop]


def followup(request, raw: str) -> dict | None:
    """Read a question in the light of the conversation. {"go": url} (a page), {"q": text} (the question with the
    subject filled in, plus "name"), {"reset": True}, or None when it stands on its own."""
    s = (raw or "").strip().rstrip("?.! ")
    if not s:
        return None
    if SHOW_RX.match(s):
        return {"go": "/chat"}
    if RESET_RX.match(s):
        return {"go": "/chat?clear=1"}
    ctx = last_entity(request)
    if not ctx or len(s.split()) > 18:
        return None
    from app import company_route as cr
    toks = re.findall(r"[A-Za-z0-9&'’]+", s)
    try:
        if cr.find_major_in(toks):                       # it names a company itself: a new subject
            return None
    except Exception:  # noqa: BLE001
        return None
    pron = PRONOUN_RX.search(s)
    topic = _topic_of(s)
    left = _leftover(s)
    if ctx["k"] == "company" and topic and not left:
        return {"go": f"/s1/{ctx['id']}?" + urlencode({"topic": topic, "q": raw, "cx": 1}), "name": ctx["n"]}
    if pron and not left or pron and len(left) <= 6:
        def sub(m):
            w = m.group(1).lower()
            return f"{ctx['n']}’s" if w in POSSESSIVE else ctx["n"]
        return {"q": PRONOUN_RX.sub(sub, s), "name": ctx["n"]}
    return None
