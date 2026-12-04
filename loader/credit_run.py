"""Use up the Anthropic credit before it expires (owner, 2026-12-03): $105.80 of Team API credit, gone Dec 13 2026 7:00 PM EST.

Baseline explanations (the short tier of app/autoexplain.py) written in bulk through the Message Batches API at half
price, straight to Anthropic with CATEGORIZE_API_KEY (never OpenRouter). Highest-traffic entity pages first (Sonnet 5.5 for
the top TOP_SONNET, Haiku 5.5 for the rest), then the largest organizations by revenue and assets. "Explain more"
(Opus) is NEVER made here: it runs only when a person clicks it.

    python -m loader.credit_run pick [--days 60]     choose and rank the pages (events page views, then the biggest orgs)
    python -m loader.credit_run pilot                a small batch (about $1) to measure cost and read the quality
    python -m loader.credit_run run                  the loop: collect ended batches, submit the next, until the budget
    python -m loader.credit_run status               credit spent and remaining, counts
    python -m loader.credit_run cancel               cancel every batch still running

Guards: nothing new once committed dollars (done + estimated for running batches + other spend measured since the start)
would leave less than KEEP of the credit; no new batches after LAST_SUBMIT; every batch still running at CANCEL_AT is
cancelled. Results are written only when the model's numbers all appear in the page's data (answer.numbers_ok), only
where no baseline is cached yet (never regenerated), and the page renders them inline from then on.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html as html_mod
import json
import os
import re
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row

from loader import ntee

EST = ZoneInfo("America/New_York")
CREDIT_TOTAL = float(os.environ.get("CREDIT_TOTAL", "105.80"))
KEEP = float(os.environ.get("CREDIT_KEEP", "5"))                   # stop new batches when about this much remains (CREDIT_KEEP; 20 while cross-indexing is reserved)
LAST_SUBMIT = dt.datetime(2026, 12, 12, 17, 0, tzinfo=EST)         # a batch takes up to 24 h: all done well before the expiry
CANCEL_AT = dt.datetime(2026, 12, 13, 15, 0, tzinfo=EST)           # anything still running is cancelled (nothing queued at 5 PM)
TOP_SONNET = int(os.environ.get("CREDIT_TOP_SONNET", "3000"))
SONNET, HAIKU = "claude-sonnet-5-5", "claude-haiku-5-5"
CHUNK = int(os.environ.get("CREDIT_CHUNK", "2000"))                # requests per batch
API = "https://api.anthropic.com/v1/messages/batches"
# Pilot 2026-12-03: about half the answers failed the site's number check because the model rounded counts into digits that are
# not in DATA ("about 950", "2,000 nonprofits"). This rule is added to the system prompt for every batch.
NUMBER_RULE = """

NUMBER RULE (strict): every figure you write in digits must appear in DATA exactly as it is there (a dollar amount may be \
rounded as the rules above say, such as "$4.6 billion"). Never round a count or a dollar amount to a figure DATA does not \
contain, never add up or estimate, and never write "about 950" or "over 1,000". When you want to say roughly how many, use \
words ("well over a thousand", "dozens", "hundreds") or give the exact figure from DATA."""
DEFAULT_UNIT = {SONNET: 0.0070, HAIKU: 0.0004}                     # dollars per page until measured
MAX_PENDING = 3                                                    # batches running at once
ENTITY_RE = (r"^/(org|person|contractor|institution|student-loans/trust|politics/donor|politics/committee|corporate/insider|"
             r"corporate/company|corporate/form-d|federal-spending/recipient|lobbying/client|lobbying/firm|lobbying/lobbyist)/")

DDL = """
CREATE TABLE IF NOT EXISTS credit_targets (
  id bigserial PRIMARY KEY, path text UNIQUE NOT NULL, prio integer NOT NULL, tier text NOT NULL, source text NOT NULL,
  views integer, status text NOT NULL DEFAULT 'pending', batch_id text, note text, updated timestamptz DEFAULT now());
CREATE INDEX IF NOT EXISTS credit_targets_pending ON credit_targets (prio) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS credit_payloads (target_id bigint PRIMARY KEY, data bytea NOT NULL);
CREATE TABLE IF NOT EXISTS credit_ledger (
  batch_id text PRIMARY KEY, purpose text NOT NULL, model text NOT NULL, requests integer NOT NULL, est numeric NOT NULL,
  cost numeric, written integer, rejected integer, status text NOT NULL DEFAULT 'sent',
  created timestamptz DEFAULT now(), ended timestamptz, note text);
CREATE TABLE IF NOT EXISTS credit_state (key text PRIMARY KEY, value jsonb NOT NULL, updated timestamptz DEFAULT now());
"""


def connect() -> psycopg.Connection:
    from app.config import DATABASE_URL
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True, application_name="np-credit-run")


def ensure(conn) -> None:
    conn.execute(DDL)


def key_of(path: str) -> str:
    import hashlib
    return hashlib.sha256(f"base|{path}|".encode()).hexdigest()


# --- choosing the pages ------------------------------------------------------------------------------------------

def pick(days: int = 60) -> None:
    from app import slugs
    with connect() as conn:
        ensure(conn)
        have = conn.execute("SELECT count(*) AS n FROM credit_targets").fetchone()["n"]
        print(f"pick: {have} targets already", flush=True)
        rows = conn.execute("""SELECT path, count(*) AS n FROM events
                               WHERE name = 'page' AND ua_class = 'human' AND status = 200 AND ts > now() - make_interval(days => %s)
                                 AND path ~ %s AND path NOT LIKE '%%/%%/%%/%%' GROUP BY path ORDER BY n DESC LIMIT 400000""",
                            (days, ENTITY_RE)).fetchall()
        print(f"pick: {len(rows)} visited entity pages", flush=True)
        prio = conn.execute("SELECT coalesce(max(prio), 0) AS p FROM credit_targets").fetchone()["p"]
        batch = []
        for r in rows:
            prio += 1
            batch.append((r["path"], prio, "sonnet" if prio <= TOP_SONNET else "haiku", "visited", r["n"]))
        _insert(conn, batch)
        # the largest organizations by revenue, then by assets, interleaved (canonical readable address)
        orgs = conn.execute("""(SELECT ein, name FROM organizations WHERE latest_total_revenue IS NOT NULL ORDER BY latest_total_revenue DESC LIMIT 60000)
                               UNION ALL
                               (SELECT ein, name FROM organizations WHERE latest_total_assets IS NOT NULL ORDER BY latest_total_assets DESC LIMIT 60000)""").fetchall()
        seen, batch = set(), []
        for r in orgs:
            p = slugs.canonical("org", r["ein"], r["name"])
            if p in seen:
                continue
            seen.add(p)
            prio += 1
            batch.append((p, prio, "haiku", "org-size", None))
        _insert(conn, batch)
        # drop what already has a baseline cached
        conn.execute("""UPDATE credit_targets t SET status = 'cached' WHERE status = 'pending' AND EXISTS (
                          SELECT 1 FROM nl_explain n WHERE n.url = t.path AND n.html <> '' AND n.version <> 'deep')""")
        print(conn.execute("SELECT status, tier, count(*) AS n FROM credit_targets GROUP BY 1, 2 ORDER BY 1, 2").fetchall(), flush=True)


def _insert(conn, rows) -> None:
    for i in range(0, len(rows), 5000):
        with conn.cursor() as c:
            c.executemany("INSERT INTO credit_targets (path, prio, tier, source, views) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (path) DO NOTHING",
                          rows[i:i + 5000])


# --- building and sending a batch ----------------------------------------------------------------------------------

def _build(args):
    tid, path, model = args
    from app import explain
    try:
        data, q = explain.page_data(path)
        if not data:
            return tid, None, "no data"
        c = explain.compact(data)
        user = f"Page: {path}\nSearch typed: {q or '(none)'}\n\nDATA: {json.dumps(c, default=str)}"
        body = {"model": model, "max_tokens": 1200, "thinking": ntee.thinking_off(model), "system": explain.SYSTEM + NUMBER_RULE,
                "output_config": {"format": {"type": "json_schema", "schema": explain.SCHEMA}},
                "messages": [{"role": "user", "content": user}]}
        return tid, (body, zlib.compress(json.dumps(c, default=str).encode())), None
    except Exception as e:  # noqa: BLE001
        return tid, None, f"{type(e).__name__}: {str(e)[:120]}"


def unit_cost(conn, model: str) -> float:
    r = conn.execute("SELECT sum(cost) AS c, sum(written + rejected) AS n FROM credit_ledger WHERE model = %s AND status = 'done' AND purpose <> 'pilot-skip'",
                     (model,)).fetchone()
    return float(r["c"]) / r["n"] if r["c"] and r["n"] else DEFAULT_UNIT[model]


def other_spend(conn) -> float:
    """Dollars other FURP jobs on this key have spent since the run started (S-1 people extraction logs its cost)."""
    try:
        now = float(conn.execute("SELECT coalesce(sum(cost), 0) AS c FROM s1_people_done").fetchone()["c"])
    except Exception:  # noqa: BLE001
        return 0.0
    st = conn.execute("SELECT value FROM credit_state WHERE key = 'start'").fetchone()
    if not st:
        conn.execute("INSERT INTO credit_state (key, value) VALUES ('start', %s)", (json.dumps({"s1": now, "at": dt.datetime.now(EST).isoformat()}),))
        return 0.0
    return max(0.0, now - float(st["value"].get("s1", now)))


def committed(conn) -> tuple[float, float, float]:
    r = conn.execute("""SELECT coalesce(sum(cost) FILTER (WHERE status = 'done'), 0) AS done,
                               coalesce(sum(est) FILTER (WHERE status = 'sent'), 0) AS pend FROM credit_ledger""").fetchone()
    try:                                              # the cross-indexing batches (loader/xlink_llm.py) draw on the same credit
        x = float(conn.execute("SELECT coalesce(sum(coalesce(cost, est)), 0) AS c FROM xlink_ledger").fetchone()["c"])
    except Exception:  # noqa: BLE001
        x = 0.0
    return float(r["done"]) + x, float(r["pend"]), other_spend(conn)


def submit(conn, limit: int, purpose: str = "run", model_only: str | None = None, only_ids: list | None = None) -> str | None:
    import httpx
    done, pend, other = committed(conn)
    room = CREDIT_TOTAL - KEEP - done - pend - other
    now = dt.datetime.now(EST)
    if now > LAST_SUBMIT:
        print("no new batches after the submit deadline", flush=True)
        return None
    if room <= 0.25:
        print(f"budget reached: done ${done:.2f} + running ${pend:.2f} + other ${other:.2f} of ${CREDIT_TOTAL - KEEP:.2f}", flush=True)
        return None
    where = "status = 'pending'" + (f" AND tier = '{model_only}'" if model_only else "")
    if only_ids:
        rows = conn.execute("SELECT id, path, tier FROM credit_targets WHERE id = ANY(%s)", (only_ids,)).fetchall()
    else:
        rows = conn.execute(f"SELECT id, path, tier FROM credit_targets WHERE {where} ORDER BY prio LIMIT %s", (limit,)).fetchall()
    if not rows:
        print("nothing pending", flush=True)
        return None
    model = SONNET if rows[0]["tier"] == "sonnet" else HAIKU
    rows = [r for r in rows if (SONNET if r["tier"] == "sonnet" else HAIKU) == model]
    unit = unit_cost(conn, model)
    n_fit = max(1, int(room / unit))
    rows = rows[:n_fit]
    t0 = time.time()
    with ThreadPoolExecutor(4) as ex:
        built = list(ex.map(_build, [(r["id"], r["path"], model) for r in rows]))
    reqs, ids = [], []
    for tid, res, err in built:
        if res is None:
            conn.execute("UPDATE credit_targets SET status = 'skip', note = %s, updated = now() WHERE id = %s", (err, tid))
            continue
        body, payload = res
        reqs.append({"custom_id": f"t{tid}", "params": body})
        ids.append(tid)
        conn.execute("INSERT INTO credit_payloads (target_id, data) VALUES (%s, %s) ON CONFLICT (target_id) DO UPDATE SET data = excluded.data", (tid, payload))
    if not reqs:
        return None
    r = httpx.post(API, timeout=900, headers=ntee.anthropic_headers(), json={"requests": reqs})
    if r.status_code != 200:
        print(f"batch create failed: HTTP {r.status_code}", flush=True)       # the body can echo the request: not printed
        return None
    bid = r.json()["id"]
    est = len(reqs) * unit
    conn.execute("INSERT INTO credit_ledger (batch_id, purpose, model, requests, est) VALUES (%s, %s, %s, %s, %s)", (bid, purpose, model, len(reqs), est))
    conn.execute("UPDATE credit_targets SET status = 'sent', batch_id = %s, updated = now() WHERE id = ANY(%s)", (bid, ids))
    print(f"batch {bid}: {len(reqs)} pages on {model}, about ${est:.2f} (built in {time.time() - t0:.0f}s); done ${done:.2f}, running ${pend:.2f}, other ${other:.2f}", flush=True)
    return bid


# --- collecting --------------------------------------------------------------------------------------------------

def collect(conn) -> int:
    import httpx
    from app import answer
    n_done = 0
    for led in conn.execute("SELECT batch_id, model FROM credit_ledger WHERE status = 'sent' ORDER BY created").fetchall():
        bid, model = led["batch_id"], led["model"]
        b = httpx.get(f"{API}/{bid}", timeout=60, headers=ntee.anthropic_headers()).json()
        if b.get("processing_status") != "ended":
            continue
        prices = {k: v / 2 for k, v in ntee.PRICES[model].items()}
        members = {f"t{r['id']}": r["path"] for r in conn.execute("SELECT id, path FROM credit_targets WHERE batch_id = %s", (bid,)).fetchall()}
        payloads = {f"t{r['target_id']}": r["data"] for r in conn.execute(
            "SELECT p.target_id, p.data FROM credit_payloads p JOIN credit_targets t ON t.id = p.target_id WHERE t.batch_id = %s", (bid,)).fetchall()}
        written = rejected = 0
        cost = 0.0
        log_rows, seen = [], set()
        with httpx.stream("GET", b["results_url"], timeout=900, headers=ntee.anthropic_headers()) as rr:
            for line in rr.iter_lines():
                if not line.strip():
                    continue
                row = json.loads(line)
                cid = row.get("custom_id")
                path = members.get(cid)
                if not path:
                    continue
                seen.add(cid)
                res = row.get("result") or {}
                status, note = "rejected", None
                if res.get("type") == "succeeded":
                    msg = res["message"]
                    u = msg.get("usage") or {}
                    c_cost = sum((u.get(k) or 0) * v / 1e6 for k, v in prices.items())
                    cost += c_cost
                    parsed, _usage, err = ntee.anthropic_answer(msg)
                    text = ((parsed or {}).get("explanation") or "").strip() if isinstance(parsed, dict) else ""
                    c = json.loads(zlib.decompress(payloads[cid])) if cid in payloads else None
                    if text and c is not None and answer.numbers_ok(text, c):
                        out = f"<p>{html_mod.escape(answer.no_em_dash(text))}</p>"
                        r = conn.execute("""INSERT INTO nl_explain (key, url, version, html) VALUES (%s, %s, 'base', %s)
                                            ON CONFLICT (key) DO UPDATE SET html = excluded.html, created = now()
                                            WHERE nl_explain.html = '' RETURNING 1""", (key_of(path), path[:2000], out))
                        status = "done"
                        written += 1
                        log_rows.append((path[:500], _kind(path), "generated", model, int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0), round(c_cost, 6), "batch", "credit-run"))
                    else:
                        rejected += 1
                        note = err or ("numbers" if text else "empty")
                else:
                    rejected += 1
                    note = f"batch {res.get('type')}"
                conn.execute("UPDATE credit_targets SET status = %s, note = %s, updated = now() WHERE batch_id = %s AND id = %s",
                             (status, note, bid, int(cid[1:])))
        for cid, path in members.items():            # no result for it (expired or cancelled): back to the queue unless we are cancelling
            if cid not in seen:
                conn.execute("UPDATE credit_targets SET status = 'pending', batch_id = NULL, updated = now() WHERE id = %s AND status = 'sent'", (int(cid[1:]),))
        if log_rows:
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO explain_log (url, entity_kind, outcome, model, input_tokens, output_tokens, cost, ip_bucket, visitor)
                                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""", log_rows)
        conn.execute("DELETE FROM credit_payloads WHERE target_id IN (SELECT id FROM credit_targets WHERE batch_id = %s)", (bid,))
        conn.execute("UPDATE credit_ledger SET status = 'done', cost = %s, written = %s, rejected = %s, ended = now() WHERE batch_id = %s",
                     (round(cost, 4), written, rejected, bid))
        print(f"collected {bid}: {written} written, {rejected} rejected, ${cost:.2f}", flush=True)
        n_done += 1
    return n_done


def _kind(path: str) -> str:
    from app import autoexplain
    return autoexplain.entity_kind(path)


def cancel(conn) -> None:
    import httpx
    for led in conn.execute("SELECT batch_id FROM credit_ledger WHERE status = 'sent'").fetchall():
        r = httpx.post(f"{API}/{led['batch_id']}/cancel", timeout=60, headers=ntee.anthropic_headers())
        print("cancel", led["batch_id"], r.status_code, flush=True)


# --- the loop, status ----------------------------------------------------------------------------------------------

def run(poll: int = 180) -> None:
    from app import db as appdb
    appdb.pool.open(wait=True)
    with connect() as conn:
        ensure(conn)
        while True:
            now = dt.datetime.now(EST)
            if now >= CANCEL_AT:
                cancel(conn)
                collect(conn)
                print("cancel time reached; nothing is queued", flush=True)
                return
            collect(conn)
            pend = conn.execute("SELECT count(*) AS n FROM credit_ledger WHERE status = 'sent'").fetchone()["n"]
            if pend < MAX_PENDING and now <= LAST_SUBMIT:
                bid = submit(conn, CHUNK)
                if bid is None and pend == 0:
                    left = conn.execute("SELECT count(*) AS n FROM credit_targets WHERE status = 'pending'").fetchone()["n"]
                    print(f"idle: budget or queue exhausted ({left} pages still pending)", flush=True)
                    return
            elif pend == 0 and now > LAST_SUBMIT:
                return
            time.sleep(poll)


def status() -> dict:
    with connect() as conn:
        ensure(conn)
        done, pend, other = committed(conn)
        rows = conn.execute("SELECT status, tier, count(*) AS n FROM credit_targets GROUP BY 1, 2 ORDER BY 1, 2").fetchall()
        led = conn.execute("SELECT status, count(*) AS n, coalesce(sum(requests), 0) AS reqs, coalesce(sum(written), 0) AS written FROM credit_ledger GROUP BY 1").fetchall()
        out = {"credit_total": CREDIT_TOTAL, "spent_done": round(done, 2), "running_estimate": round(pend, 2), "other_jobs_since_start": round(other, 2),
               "remaining_est": round(CREDIT_TOTAL - done - pend - other, 2), "targets": rows, "batches": led}
        print(json.dumps(out, indent=1, default=str))
        return out


def pilot() -> None:
    from app import db as appdb
    appdb.pool.open(wait=True)
    with connect() as conn:
        ensure(conn)
        s = [r["id"] for r in conn.execute("SELECT id FROM credit_targets WHERE status = 'pending' AND tier = 'sonnet' ORDER BY prio LIMIT 40").fetchall()]
        h = [r["id"] for r in conn.execute("SELECT id FROM credit_targets WHERE status = 'pending' AND tier = 'haiku' ORDER BY prio LIMIT 100").fetchall()]
        for ids, tier in ((s, "sonnet"), (h, "haiku")):
            if ids:
                conn.execute("UPDATE credit_targets SET tier = %s WHERE id = ANY(%s)", (tier, ids))
                submit(conn, len(ids), purpose="pilot", only_ids=ids)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["pick", "pilot", "run", "status", "cancel", "collect"])
    ap.add_argument("--days", type=int, default=60)
    a = ap.parse_args(argv)
    if a.cmd == "pick":
        from app import db as appdb
        appdb.pool.open(wait=True)
        pick(a.days)
    elif a.cmd == "pilot":
        pilot()
    elif a.cmd == "run":
        run()
    elif a.cmd == "collect":
        from app import db as appdb
        appdb.pool.open(wait=True)
        with connect() as conn:
            collect(conn)
    elif a.cmd == "cancel":
        with connect() as conn:
            cancel(conn)
    else:
        status()


if __name__ == "__main__":
    main()
