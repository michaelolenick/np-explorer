"""Cross-indexing people with the model (owner, 2026-12-03, part of the Anthropic credit run, loader/credit_run.py).

The people index (person_index, 140M records from 20 sources) already groups records by name plus a shared company,
address, city or birth month. This finds the links that heuristic misses (and rejects the ones it would wrongly make):
the same person as a Form D related person, an SEC insider, an ADV owner, an IAPD adviser and on 990 officer lists.

    python -m loader.xlink_llm candidates --n 60000     sample name groups that span two or more sources
    python -m loader.xlink_llm submit1 [--limit N]      stage 1: Haiku batch proposes which records are one person
    python -m loader.xlink_llm collect                  write proposals with confidence; stage 2 candidates are marked
    python -m loader.xlink_llm submit2 [--limit N]      stage 2: Sonnet batch verifies the confident proposals
    python -m loader.xlink_llm status

Proposals are stored in person_links with a confidence; only links both stages rate >= PUBLISH (0.9) are published
(status 'published', shown on /who/person/<id> by app/person_links.py); everything else stays 'review'.
Spend goes in xlink_ledger and counts against the credit (loader.credit_run.committed adds it).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

import httpx

from loader import ntee
from loader.credit_run import connect, ensure as ensure_credit

PUBLISH = 0.9
HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-5"
API = "https://api.anthropic.com/v1/messages/batches"
SEED_SRC = ("formd", "iapd", "advown", "secins")
CHUNK = 3000
KEEP = float(os.environ.get("CREDIT_KEEP", "5"))
DDL = """
CREATE TABLE IF NOT EXISTS xlink_groups (
  id bigserial PRIMARY KEY, sk text NOT NULL, first text NOT NULL, rec_ids bigint[] NOT NULL, stage int NOT NULL DEFAULT 0,
  status text NOT NULL DEFAULT 'pending', batch_id text, proposal jsonb, UNIQUE (sk, first));
CREATE INDEX IF NOT EXISTS xlink_groups_status ON xlink_groups (status, stage);
CREATE TABLE IF NOT EXISTS person_links (
  id_a bigint NOT NULL, id_b bigint NOT NULL, confidence real NOT NULL, reason text, status text NOT NULL DEFAULT 'review',
  stage1 real, stage2 real, group_id bigint, created timestamptz DEFAULT now(), PRIMARY KEY (id_a, id_b));
CREATE INDEX IF NOT EXISTS person_links_b ON person_links (id_b);
CREATE INDEX IF NOT EXISTS person_links_pub ON person_links (id_a) WHERE status = 'published';
CREATE TABLE IF NOT EXISTS xlink_ledger (
  batch_id text PRIMARY KEY, stage int NOT NULL, model text NOT NULL, requests int NOT NULL, est numeric NOT NULL, cost numeric,
  status text NOT NULL DEFAULT 'sent', created timestamptz DEFAULT now(), ended timestamptz);
"""
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["groups"],
          "properties": {"groups": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                              "required": ["members", "confidence", "reason"],
                                                              "properties": {"members": {"type": "array", "items": {"type": "integer"}},
                                                                             "confidence": {"type": "number"}, "reason": {"type": "string"}}}}}}
SYSTEM1 = """You link records about people in public records (nonprofit tax-return officer lists, SEC Form D related persons, SEC \
insider filings, investment adviser registrations and owners, state business filings, public payrolls, patents, trademarks). \
All records in a request share a surname key and a first name, so the name alone proves nothing: many different people are \
called John Smith. Decide which records are the SAME real person.

Evidence for the same person: the same or related organization, the same address or city and state, overlapping years, the \
same middle name or initial, a plausible role history (an officer of a fund and an adviser owner of the same firm), a birth \
year or month that agrees. Evidence against: different middle names, birth years that differ, far-apart places with unrelated \
organizations in the same years, a common name with nothing else in common. When in doubt leave records out: a wrong link is \
worse than a missing one.

Return JSON: "groups", each with "members" (the numbers in brackets, 2 or more records that are one person), "confidence" \
(0 to 1: 0.95 or more only when several facts agree and nothing disagrees; 0.5 when plausible but thin) and "reason" (one \
short plain sentence naming the evidence). Records you cannot link go in no group. No groups at all is a fine answer."""
SYSTEM2 = SYSTEM1 + """

You are the second reader. A first reader proposed the groups shown after the records. Check each one against the records \
yourself, strictly: confirm it only if you would stake your name on it. Return the groups you confirm (you may drop members \
that do not fit), each with your own confidence."""


def ensure(conn) -> None:
    ensure_credit(conn)
    conn.execute(DDL)


def _rec_line(i: int, r: dict) -> str:
    bits = [f"[{i}] {r['src']}: {r['name']}"]
    for k, lab in (("role", "role"), ("org", "org"), ("city", "city"), ("state", "state")):
        if r.get(k):
            bits.append(f"{lab} {str(r[k])[:70]}")
    if r.get("birth"):
        bits.append(f"born {r['birth']}")
    if r.get("y1"):
        bits.append(f"years {r['y1']}-{r.get('y2') or r['y1']}")
    if r.get("amount"):
        bits.append(f"amount {r['amount']}")
    return "; ".join(bits)


# --- candidates ----------------------------------------------------------------------------------------------------

def candidates(n: int) -> None:
    with connect() as conn:
        ensure(conn)
        have = conn.execute("SELECT count(*) AS n FROM xlink_groups").fetchone()["n"]
        want = n - have
        print(f"candidates: {have} groups already, want {n}", flush=True)
        added, tries = 0, 0
        while added < want and tries < 200:
            tries += 1
            seeds = conn.execute("""SELECT DISTINCT sk, first FROM person_index TABLESAMPLE SYSTEM (0.02)
                                    WHERE src = ANY(%s) AND sk IS NOT NULL AND first IS NOT NULL AND length(first) > 2 AND length(sk) > 2 LIMIT 4000""",
                                 (list(SEED_SRC),)).fetchall()
            for s in seeds:
                rows = conn.execute("SELECT id, src FROM person_index WHERE sk = %s AND first = %s LIMIT 40", (s["sk"], s["first"])).fetchall()
                if not (2 <= len(rows) <= 24) or len({r["src"] for r in rows}) < 2:
                    continue
                if conn.execute("INSERT INTO xlink_groups (sk, first, rec_ids) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1",
                                (s["sk"], s["first"], [r["id"] for r in rows])).fetchone():
                    added += 1
                if added >= want:
                    break
            print(f"candidates: +{added} ({tries} samples)", flush=True)
    print("candidates done", flush=True)


# --- batches -------------------------------------------------------------------------------------------------------

def _committed(conn) -> float:
    r = conn.execute("""SELECT coalesce((SELECT sum(cost) FROM credit_ledger WHERE status = 'done'), 0)
                            + coalesce((SELECT sum(est) FROM credit_ledger WHERE status = 'sent'), 0)
                            + coalesce((SELECT sum(coalesce(cost, est)) FROM xlink_ledger), 0) AS c""").fetchone()
    return float(r["c"])


def submit(stage: int, limit: int) -> None:
    from loader import credit_run as cr
    model, system = (HAIKU, SYSTEM1) if stage == 1 else (SONNET, SYSTEM2)
    with connect() as conn:
        ensure(conn)
        unit = {1: 0.0001, 2: 0.0016}[stage]
        m = conn.execute("SELECT avg(cost / requests) AS u FROM xlink_ledger WHERE stage = %s AND status = 'done'", (stage,)).fetchone()["u"]
        unit = float(m) if m else unit
        room = cr.CREDIT_TOTAL - KEEP - _committed(conn) - cr.other_spend(conn)
        n_fit = int(room / unit)
        if n_fit < 1:
            print("no room in the credit", flush=True)
            return
        want_stage, want_status = (0, "pending") if stage == 1 else (1, "verify")
        rows = conn.execute("SELECT id, rec_ids, proposal FROM xlink_groups WHERE status = %s AND stage = %s ORDER BY id LIMIT %s",
                            (want_status, want_stage, min(limit, n_fit, CHUNK))).fetchall()
        if not rows:
            print("nothing to submit", flush=True)
            return
        recs = {r["id"]: r for r in conn.execute("""SELECT id, src, name, role, org, city, state, birth, y1, y2, amount FROM person_index
                                                   WHERE id = ANY(%s)""", ([i for g in rows for i in g["rec_ids"]],)).fetchall()}
        reqs, ids = [], []
        for g in rows:
            ordered = [recs[i] for i in g["rec_ids"] if i in recs]
            if len(ordered) < 2:
                conn.execute("UPDATE xlink_groups SET status = 'skip' WHERE id = %s", (g["id"],))
                continue
            lines = [_rec_line(k, r) for k, r in enumerate(ordered, 1)]
            user = "Records:\n" + "\n".join(lines)
            if stage == 2:
                user += "\n\nFirst reader's groups:\n" + json.dumps(g["proposal"])
            body = {"model": model, "max_tokens": 1500, "thinking": ntee.thinking_off(model), "system": system,
                    "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
                    "messages": [{"role": "user", "content": user}]}
            reqs.append({"custom_id": f"g{g['id']}", "params": body})
            ids.append(g["id"])
        r = httpx.post(API, timeout=900, headers=ntee.anthropic_headers(), json={"requests": reqs})
        if r.status_code != 200:
            print(f"batch create failed: HTTP {r.status_code}", flush=True)
            return
        bid = r.json()["id"]
        conn.execute("INSERT INTO xlink_ledger (batch_id, stage, model, requests, est) VALUES (%s, %s, %s, %s, %s)", (bid, stage, model, len(reqs), len(reqs) * unit))
        conn.execute("UPDATE xlink_groups SET status = 'sent', batch_id = %s WHERE id = ANY(%s)", (bid, ids))
        print(f"stage {stage} batch {bid}: {len(reqs)} groups on {model}, about ${len(reqs) * unit:.2f}", flush=True)


def collect() -> None:
    with connect() as conn:
        ensure(conn)
        for led in conn.execute("SELECT batch_id, stage, model FROM xlink_ledger WHERE status = 'sent'").fetchall():
            bid, stage, model = led["batch_id"], led["stage"], led["model"]
            b = httpx.get(f"{API}/{bid}", timeout=60, headers=ntee.anthropic_headers()).json()
            if b.get("processing_status") != "ended":
                continue
            prices = {k: v / 2 for k, v in ntee.PRICES[model].items()}
            groups = {f"g{g['id']}": g for g in conn.execute("SELECT id, rec_ids, proposal FROM xlink_groups WHERE batch_id = %s", (bid,)).fetchall()}
            cost, links, props = 0.0, 0, 0
            with httpx.stream("GET", b["results_url"], timeout=900, headers=ntee.anthropic_headers()) as rr:
                for line in rr.iter_lines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    g = groups.get(row.get("custom_id"))
                    res = row.get("result") or {}
                    if not g:
                        continue
                    if res.get("type") != "succeeded":
                        conn.execute("UPDATE xlink_groups SET status = 'failed' WHERE id = %s", (g["id"],))
                        continue
                    msg = res["message"]
                    u = msg.get("usage") or {}
                    cost += sum((u.get(k) or 0) * v / 1e6 for k, v in prices.items())
                    parsed, _u, err = ntee.anthropic_answer(msg)
                    out = [x for x in ((parsed or {}).get("groups") or []) if isinstance(x, dict) and len(x.get("members") or []) >= 2]
                    ids = g["rec_ids"]
                    clean = []
                    for x in out:
                        mem = sorted({ids[i - 1] for i in x["members"] if isinstance(i, int) and 1 <= i <= len(ids)})
                        if len(mem) >= 2:
                            clean.append({"members": mem, "confidence": float(x.get("confidence") or 0), "reason": str(x.get("reason") or "")[:300]})
                    if stage == 1:
                        keep = [c for c in clean if c["confidence"] >= 0.3]
                        for c in keep:
                            anchor = c["members"][0]
                            for other in c["members"][1:]:
                                conn.execute("""INSERT INTO person_links (id_a, id_b, confidence, reason, stage1, group_id, status) VALUES (%s, %s, %s, %s, %s, %s, 'review')
                                                ON CONFLICT (id_a, id_b) DO NOTHING""", (anchor, other, c["confidence"], c["reason"], c["confidence"], g["id"]))
                                links += 1
                        props += len(keep)
                        verify = [c for c in keep if c["confidence"] >= 0.8]
                        conn.execute("UPDATE xlink_groups SET status = %s, stage = %s, proposal = %s WHERE id = %s",
                                     ("verify" if verify else "done", 1 if verify else 0, json.dumps(verify or keep), g["id"]))
                    else:
                        for c in clean:
                            for other in c["members"][1:]:
                                a = c["members"][0]
                                conn.execute("""UPDATE person_links SET stage2 = %s, confidence = least(coalesce(stage1, %s), %s),
                                                    status = CASE WHEN least(coalesce(stage1, %s), %s) >= %s THEN 'published' ELSE 'review' END,
                                                    reason = %s WHERE id_a = %s AND id_b = %s""",
                                             (c["confidence"], c["confidence"], c["confidence"], c["confidence"], c["confidence"], PUBLISH, c["reason"], a, other))
                                links += 1
                        conn.execute("UPDATE xlink_groups SET status = 'done', stage = 2 WHERE id = %s", (g["id"],))
            conn.execute("UPDATE xlink_ledger SET status = 'done', cost = %s, ended = now() WHERE batch_id = %s", (round(cost, 4), bid))
            print(f"collected stage {stage} {bid}: {links} links, ${cost:.2f}", flush=True)


def status() -> dict:
    with connect() as conn:
        ensure(conn)
        out = {"groups": conn.execute("SELECT status, stage, count(*) AS n FROM xlink_groups GROUP BY 1, 2 ORDER BY 1, 2").fetchall(),
               "links": conn.execute("SELECT status, count(*) AS n FROM person_links GROUP BY 1").fetchall(),
               "spend": conn.execute("SELECT stage, count(*) AS batches, coalesce(sum(coalesce(cost, est)), 0) AS dollars FROM xlink_ledger GROUP BY 1").fetchall()}
        print(json.dumps(out, indent=1, default=str))
        return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["candidates", "submit1", "collect", "submit2", "status"])
    ap.add_argument("--n", type=int, default=60000)
    ap.add_argument("--limit", type=int, default=CHUNK)
    a = ap.parse_args(argv)
    {"candidates": lambda: candidates(a.n), "submit1": lambda: submit(1, a.limit), "collect": collect,
     "submit2": lambda: submit(2, a.limit), "status": status}[a.cmd]()


if __name__ == "__main__":
    main()
