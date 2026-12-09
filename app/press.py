"""Press-release repository: /press, /press/search, /press/release/<id>, /press/org/<name>, /press/sources, /press/feed.json, /press/inbound.

Tables are in schema press (loader/press.py; extraction by rule in loader/press_extract.py). Releases are published by their authors for the
press; each page links the original and says how and when FURP received it. Every version is kept (press.versions). Claims that differ from
FURP data are flagged as possible stories, with both numbers and both sources, never as conclusions.
Inbound email: Postmark Inbound posts JSON to /press/inbound/<PRESS_INBOUND_TOKEN>; see docs/press-inbound.md.
"""
from __future__ import annotations

import hmac
import os
import re
from urllib.parse import urlparse

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app import db

router = APIRouter()
PER = 30


def _ok(conn) -> bool:
    return conn.execute("SELECT to_regclass('press.releases') AS t").fetchone()["t"] is not None


def _render(request, template, **ctx):
    from app.main import render
    return render(request, template, **ctx)


def _snippet(body: str, n: int = 320) -> str:
    return re.sub(r"\s+", " ", body or "")[:n]


@router.get("/press", response_class=HTMLResponse)
def hub(request: Request, page: int = Query(1, ge=1, le=200), topic: str = "", via: str = ""):
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        where, args = ["NOT hidden"], []
        if topic:
            where.append("id IN (SELECT release_id FROM press.topics WHERE topic = %s)")
            args.append(topic)
        if via in ("feed", "email", "wire"):
            where.append("via = %s")
            args.append(via)
        w = " AND ".join(where)
        rows = conn.execute(f"""SELECT id, org_name, title, published, first_seen, via, left(body, 400) AS body, version FROM press.releases
                                WHERE {w} ORDER BY coalesce(published, first_seen) DESC LIMIT {PER} OFFSET {(page - 1) * PER}""", args).fetchall()
        tot = conn.execute("""SELECT count(*) AS n, count(DISTINCT org_norm) AS orgs, (SELECT count(*) FROM press.versions) AS versions,
                              (SELECT count(*) FROM press.sources WHERE active AND kind = 'feed') AS sources FROM press.releases WHERE NOT hidden""").fetchone()
        topics = conn.execute("""SELECT topic, count(*) AS n FROM press.topics GROUP BY 1 ORDER BY 2 DESC LIMIT 16""").fetchall()
        flagged = conn.execute("""SELECT r.id, r.org_name, r.title, c.flag FROM press.claims c JOIN press.releases r ON r.id = c.release_id
                                  WHERE c.flag IS NOT NULL AND NOT r.hidden ORDER BY r.first_seen DESC LIMIT 8""").fetchall()
    for r in rows:
        r["snip"] = _snippet(r.pop("body"))
    return _render(request, "press.html", rows=rows, tot=tot, topics=topics, flagged=flagged, page=page, topic=topic, via=via, per=PER, q="", results=None)


@router.get("/press/search", response_class=HTMLResponse)
def search(request: Request, q: str = "", page: int = Query(1, ge=1, le=50)):
    q = q.strip()[:200]
    if len(q) < 2:
        return hub(request, 1, "", "")
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        rows = conn.execute(f"""SELECT id, org_name, title, published, first_seen, via, version,
                  ts_headline('english', body, websearch_to_tsquery('english', %s), 'MaxFragments=2,MaxWords=30,MinWords=12') AS snip
                FROM press.releases WHERE NOT hidden AND tsv @@ websearch_to_tsquery('english', %s)
                ORDER BY ts_rank(tsv, websearch_to_tsquery('english', %s)) DESC, published DESC NULLS LAST LIMIT {PER} OFFSET {(page - 1) * PER}""", (q, q, q)).fetchall()
        people = conn.execute("""SELECT name, max(role) AS role, max(org) AS org, count(*) AS n FROM press.people WHERE name_norm LIKE %s
                                 GROUP BY name ORDER BY n DESC LIMIT 10""", (re.sub(r"[^a-z0-9]+", " ", q.lower()).strip() + "%",)).fetchall()
    return _render(request, "press.html", rows=[], results=rows, people=people, q=q, page=page, per=PER, tot=None, topics=[], flagged=[], topic="", via="")


@router.get("/press/release/{rid}", response_class=HTMLResponse)
def release(request: Request, rid: int, v: int = 0):
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        r = conn.execute("SELECT * FROM press.releases WHERE id = %s AND NOT hidden", (rid,)).fetchone()
        if not r:
            raise HTTPException(404)
        vers = conn.execute("SELECT version, seen, via, length(body) AS n FROM press.versions WHERE release_id = %s ORDER BY version DESC", (rid,)).fetchall()
        shown = r
        if v:
            old = conn.execute("SELECT title, body, version, seen FROM press.versions WHERE release_id = %s AND version = %s", (rid, v)).fetchone()
            if old:
                shown = {**r, **old}
        contacts = conn.execute("SELECT name, email, phone, role FROM press.contacts WHERE release_id = %s", (rid,)).fetchall()
        people = conn.execute("SELECT name, role FROM press.people WHERE release_id = %s", (rid,)).fetchall()
        topics = conn.execute("SELECT topic FROM press.topics WHERE release_id = %s", (rid,)).fetchall()
        claims = conn.execute("SELECT sentence, number, unit, kind, flag FROM press.claims WHERE release_id = %s ORDER BY (flag IS NULL), kind LIMIT 12", (rid,)).fetchall()
        xrefs = conn.execute("SELECT kind, key, label, url, confidence, note FROM press.xrefs WHERE release_id = %s", (rid,)).fetchall()
        more = conn.execute("""SELECT id, title, coalesce(published, first_seen) AS d FROM press.releases WHERE org_norm = %s AND id <> %s AND NOT hidden
                               ORDER BY coalesce(published, first_seen) DESC LIMIT 6""", (r["org_norm"], rid)).fetchall()
    return _render(request, "press_release.html", r=r, shown=shown, vers=vers, contacts=contacts, people=people, topics=topics, claims=claims, xrefs=xrefs, more=more, v=v)


@router.get("/press/org/{norm}", response_class=HTMLResponse)
def org(request: Request, norm: str):
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        rows = conn.execute("""SELECT id, org_name, title, published, first_seen, via, version FROM press.releases WHERE org_norm = %s AND NOT hidden
                               ORDER BY coalesce(published, first_seen) DESC LIMIT 200""", (norm,)).fetchall()
        if not rows:
            raise HTTPException(404)
        src = conn.execute("SELECT how, feed_url, url FROM press.sources WHERE lower(regexp_replace(name,'[^a-zA-Z0-9]+',' ','g')) = %s LIMIT 1", (norm,)).fetchone()
        xr = conn.execute("""SELECT DISTINCT kind, key, label, url FROM press.xrefs WHERE release_id = ANY(%s)""", ([r["id"] for r in rows],)).fetchall()
    return _render(request, "press_org.html", rows=rows, oname=rows[0]["org_name"], src=src, xr=xr)


@router.get("/press/sources", response_class=HTMLResponse)
def sources(request: Request):
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        rows = conn.execute("""SELECT s.name, s.domain, s.kind, s.how, s.topic, s.feed_url, s.url, s.last_fetch, s.last_status, s.active,
                               (SELECT count(*) FROM press.releases r WHERE r.source_id = s.id) AS n FROM press.sources s
                               ORDER BY (s.kind = 'wire'), s.name""").fetchall()
    return _render(request, "press_sources.html", rows=rows)


@router.get("/press/feed.json")
def feed(since: str = "", limit: int = Query(50, ge=1, le=200), topic: str = ""):
    """JSON feed for newsX's The Wire: releases newest first, with organization, topics, contacts as printed, flags and cross-references."""
    with db.conn() as conn:
        if not _ok(conn):
            raise HTTPException(404)
        where, args = ["NOT hidden"], []
        if since:
            where.append("first_seen > %s::timestamptz")
            args.append(since)
        if topic:
            where.append("id IN (SELECT release_id FROM press.topics WHERE topic = %s)")
            args.append(topic)
        try:
            rows = conn.execute(f"""SELECT id, org_name, ein, title, url, published, first_seen, via, version, left(body, 1200) AS excerpt FROM press.releases
                                   WHERE {' AND '.join(where)} ORDER BY first_seen DESC LIMIT {limit}""", args).fetchall()
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "bad since")
        ids = [r["id"] for r in rows]
        tp = conn.execute("SELECT release_id, topic FROM press.topics WHERE release_id = ANY(%s)", (ids,)).fetchall()
        fl = conn.execute("SELECT release_id, flag FROM press.claims WHERE release_id = ANY(%s) AND flag IS NOT NULL", (ids,)).fetchall()
        xr = conn.execute("SELECT release_id, kind, label, url FROM press.xrefs WHERE release_id = ANY(%s)", (ids,)).fetchall()
    out = []
    for r in rows:
        i = r["id"]
        out.append({"id": i, "furp_url": f"https://furp.org/press/release/{i}", "organization": r["org_name"], "ein": r["ein"], "title": r["title"], "original_url": r["url"],
                    "published": r["published"].isoformat() if r["published"] else None, "received": r["first_seen"].isoformat(), "received_via": r["via"],
                    "version": r["version"], "excerpt": r["excerpt"], "topics": [t["topic"] for t in tp if t["release_id"] == i],
                    "possible_stories": [f["flag"] for f in fl if f["release_id"] == i],
                    "links": [{"kind": x["kind"], "label": x["label"], "url": "https://furp.org" + x["url"]} for x in xr if x["release_id"] == i]})
    return JSONResponse({"source": "FURP press-release repository", "count": len(out), "releases": out}, headers={"Access-Control-Allow-Origin": "*"})


# --- inbound email (Postmark Inbound webhook) ------------------------------------------------------------------------------------

CONFIRM = re.compile(r"confirm|verify|activate|opt[- ]in|double opt|one more step|subscription", re.I)
LINK = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
NOISE = re.compile(r"unsubscribe|preferences|view in browser|privacy|twitter\.com|facebook\.com|linkedin\.com|instagram\.com|mailto:", re.I)


def handle_email(conn, m: dict) -> dict:
    """Store one inbound message; a mailing-list confirmation gets its link opened once (GET, same site as the sender); anything else with a body
    becomes a release from the sender's organization."""
    from loader import press as P
    subject = (m.get("Subject") or "").strip()
    text = (m.get("TextBody") or "").strip()
    html_body = m.get("HtmlBody") or ""
    if not text and html_body:
        text = P.html_text(html_body)
    frm = m.get("FromFull") or {}
    addr = (frm.get("Email") or m.get("From") or "").lower()
    name = (frm.get("Name") or "").strip() or addr
    mid = m.get("MessageID") or m.get("MessageId") or None
    links = list(dict.fromkeys(LINK.findall(text + " " + html_body)))[:60]
    atts = [{"name": a.get("Name"), "type": a.get("ContentType"), "size": a.get("ContentLength")} for a in (m.get("Attachments") or [])]
    from datetime import datetime
    sent = P._date(m.get("Date")) if m.get("Date") else None
    kind, note, rid = "release", None, None
    domain = addr.split("@")[-1]
    if CONFIRM.search(subject) and len(text) < 3000 and not re.search(r"press release|announces|today announced", text[:600], re.I):
        kind = "confirmation"
        cand = [l for l in links if not NOISE.search(l) and CONFIRM.search(l)] or [l for l in links if not NOISE.search(l)]
        if cand:
            st, _, _ = P.http(cand[0], timeout=30)
            note = f"confirmation link opened: {urlparse(cand[0]).netloc} -> HTTP {st}"
        else:
            note = "confirmation message with no link found"
    elif len(text) < 200:
        kind, note = "short", "too short to be a release"
    row = conn.execute("""INSERT INTO press.emails (message_id, from_name, from_addr, to_addr, subject, sent, text_body, html_body, links, attachments, kind, note)
                          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s) ON CONFLICT (message_id) DO NOTHING RETURNING id""",
                       (mid, name, addr, m.get("To"), subject[:500], sent, text, html_body[:2_000_000], __import__("json").dumps(links), __import__("json").dumps(atts), kind, note)).fetchone()
    if row and kind == "release":
        org = _org_from_sender(conn, name, domain)
        rid, res = P.add_release(conn, org_name=org, title=re.sub(r"^\s*(fwd?|re):\s*", "", subject, flags=re.I) or "(no subject)", body=text, via="email",
                                 published=sent)
        conn.execute("UPDATE press.emails SET release_id = %s, note = %s WHERE id = %s", (rid, res, row[0]))
    return {"kind": kind, "release_id": rid, "note": note}


def _org_from_sender(conn, name: str, domain: str) -> str:
    r = conn.execute("SELECT name FROM press.sources WHERE kind = 'feed' AND domain = %s LIMIT 1", (domain.removeprefix("mail.").removeprefix("e."),)).fetchone()
    if r:
        return r[0]
    return re.sub(r"\s*(press|communications|media|newsroom|news|team)\b.*$", "", name, flags=re.I).strip() or domain


@router.post("/press/inbound/{token}")
def inbound(token: str, m: dict = Body(...)):
    want = os.environ.get("PRESS_INBOUND_TOKEN", "")
    if not want or not hmac.compare_digest(token, want):
        raise HTTPException(404)
    from loader import db as ldb
    conn = ldb.connect()
    try:
        res = handle_email(conn, m)
        conn.commit()
    finally:
        conn.close()
    return res
